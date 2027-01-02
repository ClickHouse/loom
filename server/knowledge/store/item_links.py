"""Row builders and statements for `loom.item_links`, `loom.address_aliases` and
`loom.item_derivations` (docs/architecture/links.md#tables-and-keys), the reads of a
links read (docs/architecture/links.md#reading-links) and the candidate read of a
search's `not_linked` filter (docs/architecture/links.md#filters). `loom.item_link_ends`
and `loom.address_alias_owners` get their rows from their materialized views only;
`delete_owned_keys`, a decision's lineage erase, deletes rows of `loom.item_link_ends`
and `loom.item_links` (docs/architecture/links.md#decision-addresses-and-lineage-links).
The table names are `server.knowledge.domain.item_links`', which the erasure shares.

A builder takes the owner (`ItemRef`) and the writer's identity (`Writer`) apart, and
every version from its caller in nanoseconds: no builder reads the clock. The write
path's reads are keyed by owner and read no FINAL: the newest version of each key, by
`LIMIT 1 BY`. A link and a derivation record copy the owner head's label set and removals
(`ItemRef`), so a read through `label_scope.where` hides them with their owner; an alias is
served only with its owner head and copies neither.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from typing import Any, Final, Literal, NamedTuple

from server.core import ch_params, governance_journal, label_scope, request_work
from server.core.background import bounded_gather
from server.core.ch import decision_reads, sequential_reads
from server.core.datetimes import to_naive_utc
from server.core.key_range import after_key_params, after_key_sql, after_named_sql
from server.core.naming import reserved_name_sql
from server.core.repo_base import _CHClient, _default_client
from server.core.tag_sql import TagFilter, tag_where
from server.knowledge.domain import source_fields
from server.knowledge.domain.addresses import canonical, key
from server.knowledge.domain.date_range import DateRange
from server.knowledge.domain.item_links import (
    ALIAS_OWNERS_TABLE,
    ALIAS_TABLE,
    DERIVATION_TABLE,
    END_AS_LINK,
    END_KEY_IN,
    ENDS_TABLE,
    EPOCH,
    FACET_ITEMS_TABLE,
    FACET_TABLE,
    FAILED_ALONE,
    LINK_KEY,
    LINK_TABLE,
    AliasKey,
    AliasReason,
    AuthorityTerms,
    DerivationCounts,
    EndRow,
    ItemRef,
    LinkAssertion,
    LinkPosition,
    LiveAlias,
    LiveRow,
    OwnedKey,
    RowPosition,
    Writer,
    first_page,
    link_ends,
    next_page,
)
from server.knowledge.store import documents
from server.knowledge.store.source_candidates import coarse_filter

# Every column of each table, in schema order.
LINK_COLUMNS: Final = (
    "org",
    "namespace",
    "owner_uri",
    "asserter",
    "relation",
    "from_address",
    "to_address",
    "from_key",
    "to_key",
    "basis",
    "authority",
    "authority_rule",
    "attributes",
    "valid_from",
    "valid_to",
    "asserted_revision",
    "asserted_at",
    "removed",
    "removed_at",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "version",
    "label_set_id",
    "reach_removed",
)
ALIAS_COLUMNS: Final = (
    "org",
    "alias_key",
    "namespace",
    "canonical_address",
    "owner_uri",
    "alias_address",
    "reason",
    "source_name",
    "asserted_revision",
    "asserted_at",
    "removed",
    "removed_at",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "version",
)
DERIVATION_COLUMNS: Final = (
    "org",
    "namespace",
    "source_uri",
    "source_name",
    "revision",
    "content_sha256",
    "profile_version",
    "profile_digest",
    "state",
    "links_written",
    "links_retracted",
    "links_invalid",
    "links_refused",
    "links_capped",
    "matches_dropped",
    "facets_written",
    "facets_dropped",
    "counts",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "version",
    "label_set_id",
    "reach_removed",
)


def _identity(writer: Writer) -> dict[str, str]:
    return {
        "agent": writer.agent,
        "user_id": writer.user_id,
        "session_id": writer.session_id,
        "actor": writer.actor,
    }


def _removal(removed_at: datetime | None) -> dict[str, Any]:
    return {"removed": int(removed_at is not None), "removed_at": removed_at or EPOCH}


def link_row(
    item: ItemRef,
    a: LinkAssertion,
    writer: Writer,
    *,
    asserted_at: datetime,
    version: int,
    removed_at: datetime | None = None,
    ends: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """One version of `a` owned by `item`, with its head's label columns, a tombstone with
    `removed_at`. `ends`: the (from, to) keys a caller already took of the canonical
    addresses (`owned_key`); without them each address is checked and keyed here,
    ValueError for one that is not canonical."""
    if ends is None:
        for address in (a.from_address, a.to_address):
            if canonical(address) != address:
                raise ValueError("address_not_canonical")
        ends = (key(item.org, a.from_address), key(item.org, a.to_address))
    return {
        "org": item.org,
        "namespace": item.namespace,
        "owner_uri": item.owner_uri,
        "asserter": a.asserter,
        "relation": a.relation,
        "from_address": a.from_address,
        "to_address": a.to_address,
        "from_key": ends[0],
        "to_key": ends[1],
        "basis": str(a.basis),
        "authority": str(a.authority),
        "authority_rule": a.authority_rule,
        "attributes": dict(a.attributes),
        "valid_from": a.valid_from or EPOCH,
        "valid_to": a.valid_to or EPOCH,
        "asserted_revision": item.revision,
        "asserted_at": asserted_at,
        **_removal(removed_at),
        **_identity(writer),
        "source_class": writer.source_class,
        "version": version,
        **item.label_columns(),
    }


def alias_row(
    item: ItemRef,
    writer: Writer,
    *,
    alias_address: str,
    canonical_address: str,
    reason: AliasReason,
    asserted_at: datetime,
    version: int,
    removed_at: datetime | None = None,
) -> dict[str, Any]:
    """One version of the alias `alias_address` -> `canonical_address` that `item`
    asserts, a tombstone with `removed_at`; `address_alias_owners` gets its copy through
    its view. ValueError for a `canonical_address` that is not canonical (a user erasure
    finds a mapping to the user's person entity by its exact address), but in the owner's
    own `lookup_form` alias, which maps the canonical form to the address as stored, a
    mirrored copy's suffix kept."""
    own = reason == AliasReason.LOOKUP_FORM and canonical_address == item.owner_uri
    if not own and canonical(canonical_address) != canonical_address:
        raise ValueError("address_not_canonical")
    return {
        "org": item.org,
        "alias_key": key(item.org, alias_address),
        "namespace": item.namespace,
        "canonical_address": canonical_address,
        "owner_uri": item.owner_uri,
        "alias_address": alias_address,
        "reason": str(reason),
        "source_name": item.source_name,
        "asserted_revision": item.revision,
        "asserted_at": asserted_at,
        **_removal(removed_at),
        **_identity(writer),
        "source_class": writer.source_class,
        "version": version,
    }


def derivation_row(
    item: ItemRef,
    writer: Writer,
    *,
    content_sha256: str,
    profile_version: int,
    profile_digest: str,
    state: Literal["current", "retracted", "pending"],
    counts: DerivationCounts,
    version: int,
) -> dict[str, Any]:
    """The derivation record of `item` at its revision, with `writer`'s identity tuple,
    `actor` and the item head's label columns; the record stores no `source_class`."""
    return {
        "org": item.org,
        "namespace": item.namespace,
        "source_uri": item.owner_uri,
        "source_name": item.source_name,
        "revision": item.revision,
        "content_sha256": content_sha256,
        "profile_version": profile_version,
        "profile_digest": profile_digest,
        "state": state,
        "links_written": counts.links_written,
        "links_retracted": counts.links_retracted,
        "links_invalid": counts.links_invalid,
        "links_refused": counts.links_refused,
        "links_capped": counts.links_capped,
        "matches_dropped": counts.matches_dropped,
        "facets_written": counts.facets_written,
        "facets_dropped": counts.facets_dropped,
        "counts": dict(counts.counts),
        **_identity(writer),
        "version": version,
        **item.label_columns(),
    }


def owned_row(org: str, namespace: str, owner_uri: str, r: LiveRow | LiveAlias) -> dict[str, Any]:
    """A live link or alias as `owner_uri`'s row, every column of it kept, addresses and
    keys among them: a tombstone the diff made (or sent again), or a row a move carries.
    The write sets a link's label columns to its owner head's."""
    return {"org": org, "namespace": namespace, "owner_uri": owner_uri, **r._asdict()}


# The columns every link insert carries, whatever the table's live schema.
_LINK_REQUIRED: Final = frozenset(
    {
        "org",
        "namespace",
        "owner_uri",
        "asserter",
        "relation",
        "from_key",
        "to_key",
        "actor",
        "source_class",
        "version",
    }
)
_LIVE_OWNED: Final = (
    "SELECT owner_uri, asserter, relation, from_address, to_address, from_key, to_key, "
    "toString(basis) AS basis, toString(authority) AS authority, authority_rule, attributes, "
    "valid_from, valid_to, asserted_revision, asserted_at, removed, removed_at, agent, "
    "user_id, session_id, actor, source_class, version, label_set_id, reach_removed "
    f"FROM {LINK_TABLE} "
    "WHERE org = {org:String} AND namespace = {ns:String} AND owner_uri IN {owners:Array(String)} "
    "ORDER BY owner_uri, asserter, relation, to_key, from_key, version DESC "
    "LIMIT 1 BY owner_uri, asserter, relation, to_key, from_key"
)
_LIVE_ALIASES: Final = (
    "SELECT owner_uri, alias_key, canonical_address, alias_address, toString(reason) AS reason, "
    "source_name, asserted_revision, asserted_at, removed, removed_at, agent, user_id, "
    "session_id, actor, source_class, version "
    f"FROM {ALIAS_OWNERS_TABLE} "
    "WHERE org = {org:String} AND namespace = {ns:String} AND owner_uri IN {owners:Array(String)} "
    "ORDER BY owner_uri, alias_key, canonical_address, version DESC "
    "LIMIT 1 BY owner_uri, alias_key, canonical_address"
)
_TIMES: Final = frozenset({"valid_from", "valid_to", "asserted_at", "removed_at"})
# The integer columns, which a JSON reader answers as text past 32 bits.
_INTS: Final = frozenset(
    {
        "from_key",
        "to_key",
        "alias_key",
        "asserted_revision",
        "removed",
        "version",
        "revision",
        "label_set_id",
    }
)


def _typed(row: dict[str, Any], names: Sequence[str]) -> dict[str, Any]:
    """`names` of a read row, times as naive UTC and integers as int."""
    return {
        n: to_naive_utc(row[n]) if n in _TIMES else int(row[n]) if n in _INTS else row[n]
        for n in names
    }


async def live_owned(
    org: str, namespace: str, owners: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, dict[OwnedKey, LiveRow]]:
    """The newest version of every link key each of `owners` holds, tombstones too (a
    write passes a tombstone's version): one keyed read per form field's worth of
    owners, on every replica's writes. An owner with none is absent."""
    client = ch or _default_client()
    out: dict[str, dict[OwnedKey, LiveRow]] = {}
    with sequential_reads():
        for part in ch_params.chunks(sorted(set(owners))):
            rows = await client.query_all(
                _LIVE_OWNED, params={"org": org, "ns": namespace, "owners": part}
            )
            for r in rows:
                live = LiveRow(**_typed(r, LiveRow._fields))
                live = live._replace(
                    attributes=dict(live.attributes), reach_removed=tuple(live.reach_removed)
                )
                out.setdefault(str(r["owner_uri"]), {})[live.key] = live
    return out


async def live_aliases(
    org: str, namespace: str, owners: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, dict[AliasKey, LiveAlias]]:
    """The newest version of every alias each of `owners` asserts, tombstones too, read
    from the owner-keyed copy (a prefix of its key), on every replica's writes."""
    client = ch or _default_client()
    out: dict[str, dict[AliasKey, LiveAlias]] = {}
    with sequential_reads():
        for part in ch_params.chunks(sorted(set(owners))):
            rows = await client.query_all(
                _LIVE_ALIASES, params={"org": org, "ns": namespace, "owners": part}
            )
            for r in rows:
                live = LiveAlias(**_typed(r, LiveAlias._fields))
                out.setdefault(str(r["owner_uri"]), {})[live.key] = live
    return out


def _owns_term(column: str) -> str:
    """`item_links.owns` in SQL over the asserter `column`, for the class bound as
    `prefixes`: an entry ending in `:`, `/` or `@` owns every asserter it starts, any
    other exactly itself."""
    return (
        f"arrayExists(p -> if(match(p, '[:/@]$'), startsWith({column}, p), {column} = p), "
        "{prefixes:Array(String)})"
    )


# The live rows one writer's class holds at given ends of one relation and direction, in
# one namespace: the key prefix bounds the read to those ends' rows of the relation and
# direction, in every namespace, and the rest filters inside that range.
_OWNED_END_ROWS: Final = (
    "SELECT end_address, owner_uri, asserter, other_address, "
    "toString(authority) AS authority, attributes, asserted_revision, label_set_id, "
    "reach_removed "
    f"FROM {ENDS_TABLE} FINAL "
    "WHERE org = {org:String} AND end_key IN {keys:Array(UInt64)} "
    "AND relation = {relation:String} AND direction = {direction:String} "
    "AND namespace = {ns:String} AND removed = 0 "
    f"AND {_owns_term('asserter')} "
    "AND ({authority:String} = '' OR toString(authority) = {authority:String}) "
    "LIMIT {limit:UInt32}"
)


async def owned_end_rows(
    org: str,
    namespace: str,
    ends: Sequence[str],
    *,
    relation: str,
    direction: Literal["out", "in"],
    prefixes: Sequence[str],
    authority: str = "",
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The live `item_link_ends` rows of `relation` whose `direction` end is one of `ends`
    and whose asserter the class `prefixes` owns, in `namespace`, at their stored
    authority (`authority` '' for either), `limit` at most: one read per form field's
    worth of ends, `limit` in all, whatever their labels and on every replica's writes,
    since the writer diffs its next write against them."""
    client = ch or _default_client()
    rows: list[dict[str, Any]] = []
    with sequential_reads():
        for part in ch_params.chunks(sorted({key(org, e) for e in ends})):
            if len(rows) >= limit:
                break
            rows += await client.query_all(
                _OWNED_END_ROWS,
                params={
                    "org": org,
                    "keys": part,
                    "relation": relation,
                    "direction": direction,
                    "ns": namespace,
                    "prefixes": list(prefixes),
                    "authority": authority,
                    "limit": limit - len(rows),
                },
            )
    return rows


# The owners of one asserter's live links of the given relations that end at an address,
# in every namespace: the key prefix (org, end_key, relation, direction) bounds the read.
_HOLDERS_AT: Final = (
    "SELECT DISTINCT namespace, owner_uri "
    f"FROM {ENDS_TABLE} FINAL "
    "WHERE org = {org:String} AND end_key = {key:UInt64} "
    "AND relation IN {relations:Array(String)} AND direction = 'in' "
    "AND asserter = {asserter:String} AND removed = 0 "
    "ORDER BY namespace, owner_uri LIMIT {limit:UInt32}"
)


async def holders_at(
    org: str,
    address: str,
    *,
    relations: Sequence[str],
    asserter: str,
    limit: int,
    ch: _CHClient | None = None,
) -> list[tuple[str, str]]:
    """The (namespace, owner) of each item whose live link of `relations`, asserted by
    `asserter`, ends at `address`, in any namespace and whatever its labels, `limit` at
    most, on every replica's writes: the owners a write of `address`'s removal rewrites."""
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            _HOLDERS_AT,
            params={
                "org": org,
                "key": key(org, address),
                "relations": list(relations),
                "asserter": asserter,
                "limit": limit,
            },
        )
    return [(str(r["namespace"]), str(r["owner_uri"])) for r in rows]


ENTITY_ALIASES_PER_KEY: Final = 32  # not a setting: the alias rows one address resolves by
# The live aliases of entity addresses under the given alias keys, in the given namespaces
# only: the `(org, alias_key, namespace)` prefix of the table's key, so a row of another
# namespace is never read or counted against a key's bound. One row past the bound per
# key shows its reader that the bound cut.
ENTITY_ALIASES_BY_KEY: Final = (
    "SELECT alias_key, namespace, alias_address, canonical_address, owner_uri, "
    f"toString(reason) AS reason FROM {ALIAS_TABLE} FINAL "
    "WHERE org = {org:String} AND alias_key IN {keys:Array(UInt64)} "
    "AND namespace IN {readable:Array(String)} AND removed = 0 "
    "AND startsWith(canonical_address, 'entity:') "
    "ORDER BY alias_key, namespace, canonical_address, owner_uri "
    f"LIMIT {ENTITY_ALIASES_PER_KEY + 1} BY alias_key"
)


async def entity_aliases_by_key(
    org: str,
    alias_keys: Sequence[int],
    readable: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The live entity aliases under `alias_keys` in the `readable` namespaces, by key,
    namespace and canonical address: ENTITY_ALIASES_PER_KEY of each key, and one more
    when it has more. One read per form field's worth of keys; none for no key or no
    namespace."""
    if not alias_keys or not readable:
        return []
    client = ch or _default_client()
    out: list[dict[str, Any]] = []
    for part in ch_params.chunks(sorted(set(alias_keys))):
        out += await client.query_all(
            ENTITY_ALIASES_BY_KEY,
            params={"org": org, "keys": part, "readable": sorted(set(readable))},
        )
    return out


# The links every reader of the namespace reads whatever changes later, tested after FINAL:
# no label set and no removal entry, since a removal can lapse when a grant or setting changes
# (docs/architecture/labels.md#lapsed-removals).
_EVERY_READER: Final = "label_set_id = 0 AND empty(reach_removed)"


def _served(columns: str, source: str, withheld: str) -> str:
    """`source`, the `FROM ... WHERE ...` of a link table's rows that select `columns`, less
    the items the term `withheld` leaves out, over `namespace` and `source_uri` as a
    document read binds it (`copy_freshness.Withheld.sql`): the owner's address read as
    `source_uri`. `source` as it is for no term."""
    if not withheld:
        return source
    return f"FROM (SELECT {columns}, namespace, owner_uri AS source_uri {source}) WHERE {withheld}"


# The live `mentions` links to entity addresses of a namespace's items every reader of it
# reads (`_EVERY_READER`), the version bound apart too, so `idx_version` prunes.
_MENTION_FORMS_ROWS: Final = (
    f"FROM {LINK_TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND relation = 'mentions' "
    "AND removed = 0 AND version >= {v:UInt64} AND version <= {upto:UInt64} "
    f"AND startsWith(to_address, 'entity:') AND {_EVERY_READER}"
)


def _mention_forms(withheld: str) -> str:
    """The entity suggestion pass's window: each address `_MENTION_FORMS_ROWS` name, less
    the items the term `withheld` leaves out, with its newest version up to `upto` and the
    hash of the address, past the position `(version, hash)` in that order. One write gives
    its links one version, so the position names the last address read and not its version
    alone, by a hash, so the stored position names no address."""
    rows = _served("to_address, version", _MENTION_FORMS_ROWS, withheld)
    return (
        f"SELECT to_address, max(version) AS v, cityHash64(to_address) AS h {rows} "
        "GROUP BY to_address HAVING (v, h) > ({v:UInt64}, {h:UInt64}) "
        "ORDER BY v, h LIMIT {limit:UInt32}"
    )


MENTION_FORMS_SINCE: Final = _mention_forms("")
CO_MENTIONS_MAX: Final = 1_000  # not a setting: a pair's co-mentions are counted up to it
# The end rows of the `mentions` links into a set of address keys of a namespace's items
# every reader of it reads (`_EVERY_READER`), read by `end_key`, the key's prefix after
# `org`.
_CO_MENTION_ROWS: Final = (
    f"FROM {ENDS_TABLE} FINAL "
    "WHERE org = {org:String} AND end_key IN {keys:Array(UInt64)} AND relation = 'mentions' "
    "AND direction = 'in' AND namespace = {ns:String} AND removed = 0 "
    f"AND {_EVERY_READER}"
)


def _co_mentions(withheld: str) -> str:
    """Per pair, the items `_CO_MENTION_ROWS` holds, less those the term `withheld` leaves
    out, that mention both of its ends, up to CO_MENTIONS_MAX: `ends` holds (pair, side 1
    or 2, address key) for every key of every pair, `keys` their distinct set. A pair with
    no common item is absent."""
    rows = _served("owner_uri, end_key", _CO_MENTION_ROWS, withheld)
    return (
        f"SELECT p, least(count(), {CO_MENTIONS_MAX}) AS n FROM ("
        "SELECT q.p AS p, l.owner_uri AS owner_uri, groupBitOr(q.side) AS sides "
        f"FROM (SELECT owner_uri, end_key {rows}) AS l "
        "INNER JOIN (SELECT e.1 AS p, e.2 AS side, e.3 AS k "
        "FROM (SELECT arrayJoin({ends:Array(Tuple(UInt32, UInt8, UInt64))}) AS e)) AS q "
        "ON q.k = l.end_key GROUP BY p, owner_uri HAVING sides = 3) "
        "GROUP BY p LIMIT {n:UInt32}"
    )


CO_MENTIONS: Final = _co_mentions("")


async def mention_forms_since(
    org: str,
    namespace: str,
    after: tuple[int, int],
    *,
    upto: int,
    limit: int,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> list[tuple[str, int, int]]:
    """`(to_address, newest version, hash)` of the live `mentions` links to entity
    addresses of the namespace's items every reader of it reads (`_EVERY_READER`), less the
    items the term `exclude` binds leaves out (`copy_freshness.Withheld.sql`), the version
    at most `upto`, past `after`, a `(version, hash)` position, by position, at most
    `limit`."""
    v, h = after
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "v": v,
        "h": h,
        "upto": upto,
        "limit": limit,
    }
    sql = _mention_forms(exclude(params)) if exclude is not None else MENTION_FORMS_SINCE
    rows = await (ch or _default_client()).query_all(sql, params=params)
    return [(str(r["to_address"]), int(r["v"]), int(r["h"])) for r in rows]


async def co_mentions(
    org: str,
    namespace: str,
    ends: Sequence[tuple[int, int, int]],
    *,
    pairs: int,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> dict[int, int]:
    """Pair index -> the namespace's items every reader of it reads (`_EVERY_READER`),
    less those `exclude` leaves out as `mention_forms_since` takes it, mentioning both of
    its ends, capped at CO_MENTIONS_MAX; `ends` as `CO_MENTIONS` binds them, for `pairs`
    pairs."""
    if not ends:
        return {}
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "keys": sorted({k for _, _, k in ends}),
        "ends": list(ends),
        "n": pairs,
    }
    sql = _co_mentions(exclude(params)) if exclude is not None else CO_MENTIONS
    rows = await (ch or _default_client()).query_all(sql, params=params)
    return {int(r["p"]): int(r["n"]) for r in rows}


async def insert_links(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """One statement of link rows (`item_links.statements` packed it): one part of
    `item_links`, one block of its end rows."""
    await (ch or _default_client()).insert(LINK_TABLE, rows, required_columns=_LINK_REQUIRED)


# One owner's whole link keys (LINK_KEY), on the link rows and read off the end rows; the
# owner and the keys' ends prune each statement's read.
_OWNER: Final = "org = {org:String} AND namespace = {ns:String} AND owner_uri = {owner:String}"
_OWNED_LINKS: Final = f"{_OWNER} AND {LINK_KEY.sql} IN {{keys:{LINK_KEY.array_type}}}"
_OWNED_ENDS: Final = (
    f"{_OWNER} AND {END_KEY_IN} AND {END_AS_LINK} IN {{keys:{LINK_KEY.array_type}}}"
)
_DELETE_SYNC: Final = " SETTINGS lightweight_deletes_sync = 2"


async def delete_owned_keys(
    org: str,
    namespace: str,
    owner_uri: str,
    keys: Sequence[OwnedKey],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Delete every version of each of the owner's `keys`, live or a tombstone, a form
    field's worth of keys at a time: their end rows, both orientations, then their link
    rows, so a run stopped between the two finds the keys again by the owner's link rows.
    Each statement waits for its delete on every replica. The deletes go inside
    `store.derived`: they finish replacing a decision's lineage set, whatever path the
    caller holds."""
    client = ch or _default_client()
    whole = sorted({(namespace, owner_uri, *k) for k in keys})
    with governance_journal.not_journalled("store.derived"):
        for part in ch_params.chunks(whole):
            params = {
                "org": org,
                "ns": namespace,
                "owner": owner_uri,
                "keys": part,
                "ends": link_ends(part),
            }
            await client.execute(
                f"DELETE FROM {ENDS_TABLE} WHERE {_OWNED_ENDS}{_DELETE_SYNC}", params
            )
            await client.execute(
                f"DELETE FROM {LINK_TABLE} WHERE {_OWNED_LINKS}{_DELETE_SYNC}", params
            )


async def insert_aliases(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """One statement of alias rows; the view copies them to the owner-keyed table."""
    await (ch or _default_client()).insert(ALIAS_TABLE, rows)


async def insert_derivations(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    await (ch or _default_client()).insert(DERIVATION_TABLE, rows)


# An owner's record written again under other label columns, every other column kept, at a
# version past its own. The filter is the inner read's: the outer one replaces columns.
_RELABEL_RECORD: Final = f"""INSERT INTO {DERIVATION_TABLE}
SELECT * REPLACE ({{label_set_id:UInt64}} AS label_set_id,
                  {{reach_removed:Array(String)}} AS reach_removed,
                  greatest(version + 1, {{now_ns:UInt64}}) AS version)
FROM (SELECT * FROM {DERIVATION_TABLE} FINAL
      WHERE org = {{org:String}} AND namespace = {{ns:String}} AND source_uri = {{uri:String}})"""


async def relabel_record(
    org: str,
    namespace: str,
    uri: str,
    *,
    label_set_id: int,
    reach_removed: Sequence[str],
    now_ns: int,
    ch: _CHClient | None = None,
) -> None:
    """The derivation record of `uri` written again with the label columns given, every
    other column kept, at a version past its own and `now_ns`; nothing when it has none.
    The record is read on every replica's writes: a replica behind the record's newest
    version would write an older one past every version."""
    params = {
        "org": org,
        "ns": namespace,
        "uri": uri,
        "label_set_id": label_set_id,
        "reach_removed": list(reach_removed),
        "now_ns": now_ns,
    }
    with sequential_reads():
        await (ch or _default_client()).execute(_RELABEL_RECORD, params)


class DerivationRecord(NamedTuple):
    """An item's derivation record as the write path reads it."""

    source_uri: str
    source_name: str
    revision: int
    content_sha256: str
    profile_version: int
    profile_digest: str
    state: str
    agent: str
    user_id: str
    session_id: str
    version: int
    failed_alone: bool  # its last derive failed alone (`FAILED_ALONE`)
    # the owner head's label columns it was written with
    label_set_id: int = 0
    reach_removed: tuple[str, ...] = ()


_RECORD_COLUMNS: Final = (
    "source_uri, source_name, revision, content_sha256, profile_version, profile_digest, "
    "toString(state) AS state, agent, user_id, session_id, version, "
    f"counts['{FAILED_ALONE}'] > 0 AS failed_alone, label_set_id, reach_removed"
)
# The record's fields that read as numbers, a flag or a list; every other field reads as
# text.
_RECORD_TYPES: Final[dict[str, Callable[[Any], Any]]] = {
    "revision": int,
    "profile_version": int,
    "version": int,
    "failed_alone": bool,
    "label_set_id": int,
    "reach_removed": tuple,
}


def _record(r: dict[str, Any]) -> DerivationRecord:
    return DerivationRecord(
        **{n: _RECORD_TYPES.get(n, str)(r[n]) for n in DerivationRecord._fields}
    )


async def derivation_records(
    org: str, namespace: str, uris: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, DerivationRecord]:
    """The derivation record of each of `uris` that has one, on every replica's writes."""
    client = ch or _default_client()
    out: dict[str, DerivationRecord] = {}
    with sequential_reads():
        for part in ch_params.chunks(sorted(set(uris))):
            rows = await client.query_all(
                f"SELECT {_RECORD_COLUMNS} FROM {DERIVATION_TABLE} FINAL "
                "WHERE org = {org:String} AND namespace = {ns:String} "
                "AND source_uri IN {uris:Array(String)}",
                params={"org": org, "ns": namespace, "uris": part},
            )
            out |= {str(r["source_uri"]): _record(r) for r in rows}
    return out


class Derivation(NamedTuple):
    """A derivation record as a writer outside the derive reads its own back."""

    revision: int
    digest: str  # `profile_digest`
    state: str


async def derivations_by_prefix(
    org: str, namespace: str, prefix: str, *, ch: _CHClient | None = None
) -> dict[str, Derivation]:
    """The derivation record of every owner of `namespace` whose address starts with
    `prefix`, by address: one range of the table's key."""
    if not prefix:
        raise ValueError("a derivation prefix reads one writer's owners; '' reads every one")
    rows = await (ch or _default_client()).query_all(
        "SELECT source_uri, revision, profile_digest, toString(state) AS state "
        f"FROM {DERIVATION_TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND startsWith(source_uri, {prefix:String})",
        params={"org": org, "ns": namespace, "prefix": prefix},
    )
    return {
        str(r["source_uri"]): Derivation(
            int(r["revision"]), str(r["profile_digest"]), str(r["state"])
        )
        for r in rows
    }


async def derivation_totals(
    org: str,
    namespace: str,
    prefix: str,
    digests: Collection[str],
    *,
    ch: _CHClient | None = None,
) -> tuple[int, int]:
    """(records, sum of their revisions) of the owners of `namespace` under `prefix` whose
    record is under one of `digests`: one aggregate over `derivations_by_prefix`'s key
    range. The digest is matched after FINAL picks each owner's newest record."""
    if not prefix:
        raise ValueError("a derivation prefix reads one writer's owners; '' reads every one")
    row = await (ch or _default_client()).query_one(
        "SELECT countIf(profile_digest IN {digests:Array(String)}) AS n, "
        "sumIf(toUInt128(revision), profile_digest IN {digests:Array(String)}) AS total "
        f"FROM {DERIVATION_TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND startsWith(source_uri, {prefix:String})",
        params={"org": org, "ns": namespace, "prefix": prefix, "digests": list(digests)},
    )
    return (int(row["n"]), int(row["total"])) if row else (0, 0)


# The items a removal of a source retracts: those whose record the source wrote and that
# are not retracted yet.
_OF_SOURCE: Final = (
    f"FROM {DERIVATION_TABLE} FINAL WHERE org = {{org:String}} AND namespace = {{ns:String}} "
    "AND source_name = {src:String}"
)
# The items past an address whose record the source wrote that read `pending`: a failed
# wave's, a deleted copy's among them. The set index on `state` skips every granule that
# holds no pending version, so the read costs the granules of those records and of the
# recent writes, past the address in the key.
_PENDING_OF_SOURCE: Final = (
    f"SELECT source_uri {_OF_SOURCE} AND state = 'pending' AND source_uri > {{after:String}} "
)
_PENDING_ORDER: Final = "ORDER BY source_uri LIMIT {limit:UInt32}"
_PENDING_ITEMS: Final = _PENDING_OF_SOURCE + _PENDING_ORDER
# Those items but one whose derive failed alone since `failed_since`.
_PENDING_NOT_SET_ASIDE: Final = (
    _PENDING_OF_SOURCE
    + f"AND NOT (counts['{FAILED_ALONE}'] > 0 AND version >= {{failed_since:UInt64}}) "
    + _PENDING_ORDER
)
# Whether the source still holds an item whose record is not retracted: a range of the
# namespace's key, read whole when it holds none.
_HOLDS_ITEMS: Final = f"SELECT 1 AS held {_OF_SOURCE} AND state IN ('pending', 'current') LIMIT 1"
# The items with a record version the source wrote past a version that reads `current`
# without a digest part, with no FINAL: the PREWHERE reads the version and source name of
# the namespace's records, and the other columns only of a granule where one passes.
# One wave gives its records one version, so the position names the address too.
_UNSTAMPED_SINCE: Final = (
    f"SELECT source_uri, version FROM {DERIVATION_TABLE} "
    "PREWHERE version >= {v:UInt64} AND source_name = {src:String} "
    "WHERE org = {org:String} AND namespace = {ns:String} AND state = 'current' "
    "AND NOT has(splitByChar(';', profile_digest), {part:String}) "
    "AND (version, source_uri) > ({v:UInt64}, {address:String}) "
    "ORDER BY version, source_uri LIMIT {n:UInt32}"
)
# A record already pending stays as it is; the filter is the inner query's, since beside
# the REPLACE `state` would be the replacement's.
_PENDING_RECORDS: Final = f"""INSERT INTO {DERIVATION_TABLE}
SELECT * REPLACE ('pending' AS state, {{actor:String}} AS actor,
                  greatest(version + 1, {{now_ns:UInt64}}) AS version)
FROM (SELECT * {_OF_SOURCE} AND state = 'current')"""
# The next page of those items past `after`: how many, and the last address. Read in key
# order, the read stops near its LIMIT instead of reading every record of the namespace.
_SOURCE_PAGE: Final = f"""SELECT count() AS items, max(source_uri) AS last
FROM (SELECT source_uri {_OF_SOURCE} AND state IN ('pending', 'current')
      AND source_uri > {{after:String}} ORDER BY source_uri LIMIT {{page:UInt32}})"""
# A page of those items: their records, a range of the table's key past `after` up to
# `last`.
_PAGE_RECORDS: Final = (
    f"{_OF_SOURCE} AND source_uri > {{after:String}} AND source_uri <= {{last:String}}"
)
_PAGE_ITEMS: Final = f"{_PAGE_RECORDS} AND state IN ('pending', 'current')"
# The rows a page's items own in a table keyed by owner, read by the key's range and the
# owners themselves, so the read costs the owners' granules only.
_OWNED_IN_PAGE: Final = (
    "org = {org:String} AND namespace = {ns:String} "
    "AND owner_uri > {after:String} AND owner_uri <= {last:String} "
    f"AND owner_uri IN (SELECT source_uri {_PAGE_ITEMS})"
)
# Each tombstone copies the newest version of a row a page's items own and passes both
# its version and its item's record's (`marked`). It is written for a live row, and
# written again for one already tombstoned at or past that record, which only a cut
# attempt on the same page or a wave since the record was marked wrote: the tombstone
# reaches `item_link_ends` again, should the view's block of its first write have been
# lost. The filter reads the row's own columns in its own query, since beside the
# REPLACE `removed` and `version` would be the replacement's.
_RETRACT_LINKS: Final = f"""INSERT INTO {LINK_TABLE}
SELECT * EXCEPT (marked) REPLACE (
    1 AS removed, now64(3, 'UTC') AS removed_at, {{actor:String}} AS actor,
    greatest(version + 1, marked, {{now_ns:UInt64}}) AS version)
FROM (
    SELECT l.*, r.version AS marked
    FROM (
        SELECT * FROM {LINK_TABLE} WHERE {_OWNED_IN_PAGE}
        ORDER BY owner_uri, asserter, relation, to_key, from_key, version DESC
        LIMIT 1 BY owner_uri, asserter, relation, to_key, from_key) AS l
    INNER JOIN (SELECT source_uri, version {_PAGE_ITEMS}) AS r ON l.owner_uri = r.source_uri
    WHERE (l.removed = 0 OR l.version >= r.version) AND {_owns_term("l.asserter")})"""
# Every alias a page's items own, read by owner and written to the alias-keyed table,
# whose view copies the tombstones back; named column by column, as the two tables differ.
_ALIAS_COLUMNS: Final = (
    "org, namespace, owner_uri, alias_key, canonical_address, alias_address, reason, "
    "source_name, asserted_revision, asserted_at, removed, removed_at, agent, user_id, "
    "session_id, actor, source_class, version"
)
_RETRACT_ALIASES: Final = f"""INSERT INTO {ALIAS_TABLE} ({_ALIAS_COLUMNS})
SELECT org, namespace, owner_uri, alias_key, canonical_address, alias_address, reason,
       source_name, asserted_revision, asserted_at, 1, now64(3, 'UTC'), agent, user_id,
       session_id, {{actor:String}}, source_class, greatest(version + 1, {{now_ns:UInt64}})
FROM (
    SELECT * FROM {ALIAS_OWNERS_TABLE} WHERE {_OWNED_IN_PAGE}
    ORDER BY owner_uri, alias_key, canonical_address, version DESC
    LIMIT 1 BY owner_uri, alias_key, canonical_address)
WHERE removed = 0"""
# Every live facet a page's items hold, read by item and written to the field-keyed
# table, whose view copies the tombstones back; named column by column, as the two tables
# differ. The item-keyed copy holds no label column: a tombstone takes its item's from the
# item's record, which holds the owner head's.
_FACET_COLUMNS: Final = (
    "org, namespace, field, value, source_uri, value_type, value_number, value_time, "
    "value_version, source_name, rule_id, revision, explain, removed, removed_at, agent, "
    "user_id, session_id, actor, source_class, version, label_set_id, reach_removed"
)
_FACETS_IN_PAGE: Final = (
    "org = {org:String} AND namespace = {ns:String} "
    "AND source_uri > {after:String} AND source_uri <= {last:String} "
    f"AND source_uri IN (SELECT source_uri {_PAGE_ITEMS})"
)
_RETRACT_FACETS: Final = f"""INSERT INTO {FACET_TABLE} ({_FACET_COLUMNS})
SELECT f.org, f.namespace, f.field, f.value, f.source_uri, f.value_type, f.value_number,
       f.value_time, f.value_version, f.source_name, f.rule_id, f.revision, f.explain, 1,
       now64(3, 'UTC'), f.agent, f.user_id, f.session_id, {{actor:String}}, f.source_class,
       greatest(f.version + 1, {{now_ns:UInt64}}), r.label_set_id, r.reach_removed
FROM (
    SELECT * FROM {FACET_ITEMS_TABLE} WHERE {_FACETS_IN_PAGE}
    ORDER BY source_uri, field, value, version DESC
    LIMIT 1 BY source_uri, field, value) AS f
INNER JOIN (SELECT source_uri, label_set_id, reach_removed {_PAGE_ITEMS}) AS r
    ON f.source_uri = r.source_uri
WHERE f.removed = 0"""
# A page's records still `pending`: one a wave wrote `current` since the page's link
# statement read may hold rows its tombstones did not read, so the next pass selects it.
_RETRACT_RECORDS: Final = f"""INSERT INTO {DERIVATION_TABLE}
SELECT * REPLACE ('retracted' AS state, {{actor:String}} AS actor,
                  greatest(version + 1, {{now_ns:UInt64}}) AS version)
FROM (SELECT * {_PAGE_RECORDS} AND state = 'pending')"""
# The rows and bytes at which a retraction forms each part and view block, not the
# server's million rows: a page of a large source writes many parts, each small in memory.
RETRACT_BLOCK_ROWS: Final = 100_000  # not a setting: bounds a retraction's memory
RETRACT_BLOCK_BYTES: Final = 64 * 1024 * 1024  # not a setting: as RETRACT_BLOCK_ROWS
_RETRACT_BLOCKS: Final = {
    "min_insert_block_size_rows": RETRACT_BLOCK_ROWS,
    "min_insert_block_size_bytes": RETRACT_BLOCK_BYTES,
}
# The link and alias tombstones of a page of items named with their records' versions,
# for a retraction whose records its content shards hold (`content_effects`): the
# statements above, the page's items given instead of read off the records.
_OWNED_GIVEN: Final = (
    "org = {org:String} AND namespace = {ns:String} AND owner_uri IN {owners:Array(String)}"
)
_RETRACT_OWNED_LINKS: Final = f"""INSERT INTO {LINK_TABLE}
SELECT * EXCEPT (marked) REPLACE (
    1 AS removed, now64(3, 'UTC') AS removed_at, {{actor:String}} AS actor,
    greatest(version + 1, marked, {{now_ns:UInt64}}) AS version)
FROM (
    SELECT l.*,
        transform(l.owner_uri, {{owners:Array(String)}}, {{marks:Array(UInt64)}}, toUInt64(0))
            AS marked
    FROM (
        SELECT * FROM {LINK_TABLE} WHERE {_OWNED_GIVEN}
        ORDER BY owner_uri, asserter, relation, to_key, from_key, version DESC
        LIMIT 1 BY owner_uri, asserter, relation, to_key, from_key) AS l
    WHERE (l.removed = 0 OR l.version >= marked) AND {_owns_term("l.asserter")})"""
_RETRACT_OWNED_ALIASES: Final = f"""INSERT INTO {ALIAS_TABLE} ({_ALIAS_COLUMNS})
SELECT org, namespace, owner_uri, alias_key, canonical_address, alias_address, reason,
       source_name, asserted_revision, asserted_at, 1, now64(3, 'UTC'), agent, user_id,
       session_id, {{actor:String}}, source_class, greatest(version + 1, {{now_ns:UInt64}})
FROM (
    SELECT * FROM {ALIAS_OWNERS_TABLE} WHERE {_OWNED_GIVEN}
    ORDER BY owner_uri, alias_key, canonical_address, version DESC
    LIMIT 1 BY owner_uri, alias_key, canonical_address)
WHERE removed = 0"""


async def pending_items(
    org: str,
    namespace: str,
    source_name: str,
    *,
    limit: int,
    failed_since: int | None = None,
    after: str = "",
    ch: _CHClient | None = None,
) -> list[str]:
    """The first `limit` items past `after`, in address order, whose derivation record
    `source_name` wrote and reads `pending`, leaving out, with `failed_since`, a record
    whose derive failed alone (`FAILED_ALONE`) at a version from `failed_since` on."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "src": source_name,
        "limit": limit,
        "after": after,
    }
    statement = _PENDING_ITEMS
    if failed_since is not None:
        statement, params["failed_since"] = _PENDING_NOT_SET_ASIDE, failed_since
    rows = await (ch or _default_client()).query_all(statement, params=params)
    return [str(r["source_uri"]) for r in rows]


async def holds_items(
    org: str, namespace: str, source_name: str, *, ch: _CHClient | None = None
) -> bool:
    """Whether an item whose derivation record `source_name` wrote still reads `pending` or
    `current`. A decision statement: it chooses whether a retired source is retracted."""
    params = {"org": org, "ns": namespace, "src": source_name}
    with decision_reads():
        return await (ch or _default_client()).query_one(_HOLDS_ITEMS, params=params) is not None


async def unstamped_since(
    org: str,
    namespace: str,
    source_name: str,
    part: str,
    after: tuple[int, str],
    *,
    limit: int,
    ch: _CHClient | None = None,
) -> list[tuple[str, int]]:
    """`(source_uri, version)` of up to `limit` derivation record versions `source_name`
    wrote past `after`, a `(version, address)` position, by position, that read
    `current` without the digest part `part` (`class=digest`). With no FINAL, a version
    a later one replaced may be among them: the caller reads each item's newest record."""
    v, address = after
    params = {
        "org": org,
        "ns": namespace,
        "src": source_name,
        "part": part,
        "v": v,
        "address": address,
        "n": limit,
    }
    rows = await (ch or _default_client()).query_all(_UNSTAMPED_SINCE, params=params)
    return [(str(r["source_uri"]), int(r["version"])) for r in rows]


async def retract_source_rows(
    org: str,
    namespace: str,
    source_name: str,
    prefixes: Sequence[str],
    *,
    actor: str,
    now_ns: int,
    links_per_item: int,
    ch: _CHClient | None = None,
) -> int:
    """Tombstone the live links of `prefixes`, every alias and every facet owned by the
    items whose pending or current record `source_name` wrote. Their `current` records
    are marked `pending` first; then, a page of items at a time in address order, the
    page's link tombstones, its alias tombstones, its facet tombstones, and its records
    still `pending` marked `retracted`.
    The first page holds as many items with `links_per_item` links (the most an item may
    hold) as one page's link rows allow (`first_page`), so it fits the per-statement bound
    of a turn lease or claim (`leases.statement_bound`), and the statement deadline
    (`LOOM_CH_TIMEOUT_WRITE_S`) outside one; each next one is sized from the rows per item
    of the page before's largest statement (`next_page`), so a page of items with many
    facets and few links is bounded too. Each statement reads the page's range of
    addresses. A failure leaves the records of the page it cut and of every page after it
    `pending`, so a retry starts at the cut page with a first page again: each attempt keeps
    what its whole pages wrote, and retries converge. While the source stays active, each
    sync turn the server runs for it takes up the `pending` records left (`pending_items`);
    a source assigned to a worker subject runs none, and its items wait for their next
    write. A record a wave wrote `current` meanwhile stays `current`, so the next call
    tombstones what the wave wrote after these statements read. A call after a whole one
    with no wave between writes no row. Each tombstone keeps its owner's identity columns,
    so it goes with the owner's user, and takes `actor`. Decision statements: they choose
    what a removal retracts.
    Sent with no deduplication token (`dedup=False`): each selects again what is left,
    which for the link statement includes the tombstones of a cut attempt on the same
    page, whose end rows it writes again. The rows written, the views' copies included."""
    client = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "src": source_name,
        "prefixes": list(prefixes),
        "actor": actor,
        "now_ns": now_ns,
    }
    floor = first_page(links_per_item)
    page, after = floor, ""
    with decision_reads():
        written = await client.execute(
            _PENDING_RECORDS, params, settings=_RETRACT_BLOCKS, dedup=False
        )
        while True:
            bounds = await client.query_one(_SOURCE_PAGE, {**params, "after": after, "page": page})
            if bounds is None or not (items := int(bounds["items"])):
                return written
            ranged = {**params, "after": after, "last": str(bounds["last"])}
            most = 0  # the rows of the page's largest statement
            for sql in (_RETRACT_LINKS, _RETRACT_ALIASES, _RETRACT_FACETS, _RETRACT_RECORDS):
                rows = await client.execute(sql, ranged, settings=_RETRACT_BLOCKS, dedup=False)
                written, most = written + rows, max(most, rows)
            page, after = next_page(items, most, floor=floor), ranged["last"]


async def retract_owned(
    org: str,
    namespace: str,
    owners: Mapping[str, int],
    prefixes: Sequence[str],
    *,
    actor: str,
    now_ns: int,
    ch: _CHClient | None = None,
) -> int:
    """The link tombstones of `prefixes` and the alias tombstones of the items `owners`
    names, each with its record's version, as a page of `retract_source_rows` writes them,
    for a retraction whose records and facets its content shards hold: both statements for
    each list of owners and versions a parameter carries. Decision statements, sent with no
    deduplication token, as that page's. The rows written, the views' copies included."""
    client = ch or _default_client()
    written = 0
    pairs = sorted(owners.items())
    for part in ch_params.chunks_multi(pairs, widths=ch_params.pair_widths):
        params: dict[str, Any] = {
            "org": org,
            "ns": namespace,
            "owners": [uri for uri, _ in part],
            "marks": [mark for _, mark in part],
            "prefixes": list(prefixes),
            "actor": actor,
            "now_ns": now_ns,
        }
        with decision_reads():
            for sql in (_RETRACT_OWNED_LINKS, _RETRACT_OWNED_ALIASES):
                written += await client.execute(sql, params, settings=_RETRACT_BLOCKS, dedup=False)
    return written


async def mark_source_pending(
    org: str,
    namespace: str,
    source_name: str,
    *,
    actor: str,
    now_ns: int,
    ch: _CHClient | None = None,
) -> int:
    """Mark `pending` every `current` record `source_name` wrote, as the first statement
    of `retract_source_rows` does, for a removal refused once its retraction ran: a
    record a wave wrote `current` meanwhile may stand over rows the retraction
    tombstoned, and a pending one reads behind. The rows written."""
    params = {"org": org, "ns": namespace, "src": source_name, "actor": actor, "now_ns": now_ns}
    with decision_reads():
        return await (ch or _default_client()).execute(
            _PENDING_RECORDS, params, settings=_RETRACT_BLOCKS, dedup=False
        )


# --- Reads of a links read ---------------------------------------------------------------

END_ARMS_MAX: Final = 128  # not a setting: the per-key arms of one statement (`_arm_rows`)
END_STATEMENTS_AT_ONCE: Final = 4  # not a setting: the statements one read runs at once
ALIASES_READ_MAX: Final = 64  # not a setting: the alias addresses one item is linked by
# A position in an end key's rows, column by column, as the primary index prunes it.
_POSITION_COLUMNS: Final = (
    "relation",
    "direction",
    "other_key",
    "namespace",
    "owner_uri",
    "asserter",
)
_POSITION_TYPES: Final = ("String", "String", "UInt64", "String", "String", "String")
# `direction` is read as the column itself: an alias of `toString(direction)` would
# shadow it in WHERE and ORDER BY, which would then compare names and lose the key order.
_END_COLUMNS: Final = (
    "end_key, relation, direction, namespace, owner_uri, asserter, other_key, end_address, "
    "other_address, basis, {served} AS served, authority_rule, attributes, valid_from, "
    "valid_to, asserted_at"
)
_ARM_ORDER: Final = "org, end_key, relation, direction, other_key, namespace, owner_uri, asserter"
# A row live at `at`: FINAL keeps each assertion's newest version, so a link asserted
# again after `at` reads from its new assertion and is absent at `at`.
_LIVE_AT: Final = (
    " AND asserted_at <= {at:DateTime64(3, 'UTC')}"
    " AND (removed = 0 OR removed_at > {at:DateTime64(3, 'UTC')})"
)
# A link that holds at `valid_at`; the epoch is an open end.
_HOLDS_AT: Final = (
    " AND (valid_from = toDateTime64(0, 3, 'UTC') OR valid_from <= {valid_at:DateTime64(3, 'UTC')})"
    " AND (valid_to = toDateTime64(0, 3, 'UTC') OR valid_to > {valid_at:DateTime64(3, 'UTC')})"
)
_DIRECTIONS: Final = ("", "out", "in")


def _position_term(i: int, at: LinkPosition | RowPosition | None, params: dict[str, Any]) -> str:
    """` AND` the rows of arm `i` past `at`: a whole link (relation, direction, other key)
    or one row (all six key columns after the end key); '' for an arm read from its
    start."""
    if at is None:
        return ""
    values: tuple[Any, ...] = at.link if isinstance(at, LinkPosition) else tuple(at)
    values = (values[0], _DIRECTIONS[values[1]], *values[2:])
    names = [f"p{i}_{j}" for j in range(len(values))]
    params.update(zip(names, values, strict=True))
    n = len(values)
    return " AND " + after_named_sql(_POSITION_COLUMNS[:n], names, _POSITION_TYPES[:n])


def _arm(
    i: int,
    at: LinkPosition | RowPosition | None,
    columns: str,
    filters: str,
    params: dict[str, Any],
    tail: str,
) -> str:
    """The arm of the `i`th key: its rows in key order past `at`, `per_end` at most, ending
    in `tail`."""
    return (
        f"(SELECT {columns} FROM {ENDS_TABLE} FINAL "
        f"WHERE org = {{org:String}} AND end_key = {{k{i}:UInt64}}"
        f"{_position_term(i, at, params)}{filters} "
        f"ORDER BY {_ARM_ORDER} LIMIT {{per_end:UInt32}}{tail})"
    )


async def _arm_rows(
    client: _CHClient,
    keys: Sequence[int],
    after: Mapping[int, LinkPosition | RowPosition],
    columns: str,
    filters: str,
    params: Mapping[str, Any],
    tail: str = "",
) -> list[dict[str, Any]]:
    """The rows of one `_arm` per key of `keys` under `UNION ALL`, each past its position
    in `after` (a key absent from it reads from its start): END_ARMS_MAX arms a statement,
    END_STATEMENTS_AT_ONCE statements at once. `tail`, a `SETTINGS` clause, ends each arm:
    after the last one it would take the place of the clause the chDB driver appends."""

    async def statement(part: tuple[int, ...]) -> list[dict[str, Any]]:
        bound = dict(params)
        arms = []
        for i, k in enumerate(part):
            bound[f"k{i}"] = k
            arms.append(_arm(i, after.get(k), columns, filters, bound, tail))
        return await client.query_all(" UNION ALL ".join(arms), params=bound)

    pages = await bounded_gather(
        END_STATEMENTS_AT_ONCE, (statement(part) for part in batched(keys, END_ARMS_MAX))
    )
    return [r for page in pages for r in page]


def _end_row(r: Mapping[str, Any]) -> EndRow:
    return EndRow(
        int(r["end_key"]),
        str(r["relation"]),
        str(r["direction"]),
        str(r["namespace"]),
        str(r["owner_uri"]),
        str(r["asserter"]),
        int(r["other_key"]),
        str(r["end_address"]),
        str(r["other_address"]),
        str(r["basis"]),
        str(r["served"]),
        str(r["authority_rule"]),
        dict(r["attributes"] or {}),
        r["valid_from"],
        r["valid_to"],
        r["asserted_at"],
    )


async def end_rows(
    org: str,
    keys: Sequence[int],
    owners: Sequence[str],
    *,
    pairs: Sequence[tuple[str, str]],
    direction: Literal["out", "in", "both"],
    terms: AuthorityTerms,
    after: Mapping[int, LinkPosition | RowPosition],
    per_end: int,
    at: datetime | None = None,
    valid_at: datetime | None = None,
    skip: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> list[EndRow]:
    """The live rows at each of `keys`, at most `per_end` per key in the key's order past
    its position in `after` (a key absent from it reads from its start), of links that
    owner namespaces in `owners` assert: the stored `(relation, direction)` `pairs`, or
    every relation in `direction` with no pairs, none under a relation `skip` names;
    under `terms`, the one authority rule. With `at`, the rows live then instead:
    asserted by then and not retracted by then, each assertion's newest version tested;
    with `valid_at`, only links that hold then. One `UNION ALL` arm per key, so each
    key's read stops at its own `LIMIT`, and END_ARMS_MAX arms a statement,
    END_STATEMENTS_AT_ONCE statements at once."""
    if not keys or not owners:
        return []
    params: dict[str, Any] = {
        "org": org,
        "owners": list(owners),
        "per_end": per_end,
        **terms.params,
    }
    filters = " AND namespace IN {owners:Array(String)}"
    if at is None:
        filters += " AND removed = 0"
    else:
        params["at"] = at
        filters += _LIVE_AT
    if valid_at is not None:
        params["valid_at"] = valid_at
        filters += _HOLDS_AT
    if pairs:
        params["pairs"] = [tuple(p) for p in pairs]  # a tuple binds as a Tuple
        filters += " AND (relation, toString(direction)) IN {pairs:Array(Tuple(String, String))}"
    elif direction != "both":
        params["direction"] = direction
        filters += " AND direction = {direction:String}"
    if skip:
        params["skip"] = list(skip)
        filters += " AND relation NOT IN {skip:Array(String)}"
    filters += f" AND {terms.where}"
    columns = _END_COLUMNS.format(served=terms.served)
    rows = await _arm_rows(ch or _default_client(), keys, after, columns, filters, params)
    return [_end_row(r) for r in rows]


async def _each_part[T](
    read: Callable[[list[T]], Awaitable[list[dict[str, Any]]]], parts: Iterable[list[T]]
) -> list[dict[str, Any]]:
    """The rows of `read` over each of `parts`, each of which one form field carries (a
    hop binds every node it reached, past what one field holds), END_STATEMENTS_AT_ONCE
    at once."""
    pages = await bounded_gather(END_STATEMENTS_AT_ONCE, (read(part) for part in parts))
    return [r for page in pages for r in page]


async def alias_rows(
    org: str, keys: Sequence[int], owners: Sequence[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The live aliases at each of `keys` that owner namespaces in `owners` assert, each
    with the item that asserts it (`owner_uri`, '' for a source's own mapping): a keyed
    read per form field's worth of keys (`_each_part`)."""
    if not keys or not owners:
        return []
    client = ch or _default_client()

    async def read(part: list[int]) -> list[dict[str, Any]]:
        return await client.query_all(
            "SELECT alias_key, namespace, canonical_address, owner_uri, alias_address, reason, "
            f"asserted_at FROM {ALIAS_TABLE} FINAL "
            "WHERE org = {org:String} AND alias_key IN {keys:Array(UInt64)} "
            "AND namespace IN {owners:Array(String)} AND removed = 0",
            params={"org": org, "keys": part, "owners": list(owners)},
        )

    return await _each_part(read, ch_params.chunks(list(keys)))


ALIAS_ROWS_PER_KEY: Final = 8  # not a setting: the aliases one target check reads of a key


async def alias_targets(
    org: str, keys: Sequence[int], *, ch: _CHClient | None = None
) -> list[tuple[int, str, str]]:
    """(alias key, namespace, canonical address) of the live aliases at each of `keys` in
    any namespace, ALIAS_ROWS_PER_KEY a key at most, those of ordinary namespaces first: a
    mirror's name sorts before most, and a key held in many places would otherwise read as
    held by mirrors alone. No reach, since only the link target check reads it and its
    answer reaches no caller. One read per form field's worth of keys."""
    client = ch or _default_client()
    out: list[tuple[int, str, str]] = []
    for part in ch_params.chunks(sorted(set(keys))):
        rows = await client.query_all(
            f"SELECT alias_key, namespace, canonical_address FROM {ALIAS_TABLE} FINAL "
            "WHERE org = {org:String} AND alias_key IN {keys:Array(UInt64)} AND removed = 0 "
            f"ORDER BY alias_key, {reserved_name_sql()}, namespace, canonical_address "
            f"LIMIT {ALIAS_ROWS_PER_KEY} BY alias_key",
            params={"org": org, "keys": part},
        )
        out += [
            (int(r["alias_key"]), str(r["namespace"]), str(r["canonical_address"])) for r in rows
        ]
    return out


async def owned_alias_addresses(
    org: str,
    owners: Mapping[tuple[str, str], Sequence[str]],
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], list[str]]:
    """The addresses the live aliases of each item `(namespace, owner_uri)` of `owners`
    name it by: the aliases it asserts whose canonical address is one of its names, its
    own addresses (one it asserts for another item names that item), the first
    ALIASES_READ_MAX of each item in key order, so every read takes the same ones: a
    key-prefix read of the owner-keyed copy per form field's worth of items, each item's
    names in one (`_each_part`)."""
    client = ch or _default_client()

    async def read(part: list[tuple[str, str]]) -> list[dict[str, Any]]:
        return await client.query_all(
            "SELECT namespace, owner_uri, alias_address "
            f"FROM {ALIAS_OWNERS_TABLE} FINAL "
            "WHERE org = {org:String} "
            "AND (namespace, owner_uri) IN {owners:Array(Tuple(String, String))} "
            "AND (namespace, owner_uri, canonical_address) IN "
            "{names:Array(Tuple(String, String, String))} "
            "AND removed = 0 ORDER BY namespace, owner_uri, alias_key, canonical_address "
            "LIMIT {n:UInt32} BY namespace, owner_uri",
            params={
                "org": org,
                "owners": part,
                "names": [(*owner, name) for owner in part for name in owners[owner]],
                "n": ALIASES_READ_MAX,
            },
        )

    def widths(owner: tuple[str, str]) -> tuple[int, int]:
        """The bytes `owner` adds to the `owners` and the `names` parameter."""
        named = sum(ch_params.rendered_width((*owner, name)) for name in owners[owner])
        return ch_params.rendered_width(owner), named

    parts = ch_params.chunks_multi(sorted(owners), widths=widths)
    out: dict[tuple[str, str], list[str]] = {}
    for r in await _each_part(read, parts):
        out.setdefault((str(r["namespace"]), str(r["owner_uri"])), []).append(
            str(r["alias_address"])
        )
    return out


# The entity alias addresses some owners asserted, each in its owner's namespace, in any
# version and so a tombstoned one too, on the owner-keyed copy's key prefix.
_ENTITY_ALIASES_OWNED: Final = (
    f"SELECT DISTINCT namespace, alias_address FROM {ALIAS_OWNERS_TABLE} "
    "WHERE org = {org:String} "
    "AND (namespace, owner_uri) IN {owners:Array(Tuple(String, String))} "
    "AND startsWith(canonical_address, 'entity:') LIMIT {limit:UInt32}"
)


async def entity_aliases_owned(
    org: str, owners: Sequence[tuple[str, str]], *, limit: int, ch: _CHClient | None = None
) -> set[tuple[str, str]]:
    """`(namespace, alias_address)` of every address an alias of an entity that an owner
    `(namespace, owner_uri)` of `owners` asserted names it by, live or retracted; past
    `limit` addresses, more than `limit` of them, so the caller can tell the bound was
    passed. One read per chunk of owners."""
    client = ch or _default_client()
    out: set[tuple[str, str]] = set()
    for part in ch_params.chunks(sorted(set(owners))):
        rows = await client.query_all(
            _ENTITY_ALIASES_OWNED, params={"org": org, "owners": part, "limit": limit + 1}
        )
        out.update((str(r["namespace"]), str(r["alias_address"])) for r in rows)
        if len(out) > limit:
            break
    return out


def _entity_alias_targets_sql(*, reach: bool) -> str:
    """The canonical addresses the live entity aliases of some alias keys of `{keys}`
    resolve to, on the table's `(org, alias_key)` key prefix, in every namespace of the
    org or, with `reach`, of `{reach}`: at most `{per_key}` of each key in each namespace."""
    scope = " AND namespace IN {reach:Array(String)}" if reach else ""
    return (
        f"SELECT namespace, alias_key, canonical_address FROM {ALIAS_TABLE} FINAL "
        f"WHERE org = {{org:String}} AND alias_key IN {{keys:Array(UInt64)}}{scope} "
        "AND removed = 0 AND startsWith(canonical_address, 'entity:') "
        "GROUP BY namespace, alias_key, canonical_address "
        "ORDER BY namespace, alias_key, canonical_address "
        "LIMIT {per_key:UInt32} BY namespace, alias_key"
    )


async def entity_alias_targets(
    org: str,
    keys: Sequence[int],
    namespaces: Sequence[str] | None,
    *,
    per_key: int,
    ch: _CHClient | None = None,
) -> dict[tuple[str, int], list[str]]:
    """`(namespace, alias_key)` for each of `keys` a live entity alias names in one of
    `namespaces` (None: every namespace of the org) -> the canonical addresses those
    aliases resolve it to there, at most `per_key`. One read per chunk of keys; none when
    there is no key or namespace."""
    if not keys or (namespaces is not None and not namespaces):
        return {}
    client = ch or _default_client()
    base: dict[str, Any] = {"org": org, "per_key": per_key}
    if namespaces is not None:
        base["reach"] = sorted(set(namespaces))
    sql = _entity_alias_targets_sql(reach=namespaces is not None)
    out: dict[tuple[str, int], list[str]] = {}
    for part in ch_params.chunks(sorted(set(keys))):
        for r in await client.query_all(sql, params={**base, "keys": part}):
            out.setdefault((str(r["namespace"]), int(r["alias_key"])), []).append(
                str(r["canonical_address"])
            )
    return out


# --- The mentions of entity addresses ----------------------------------------------------


class MentionRow(NamedTuple):
    """A live `mentions` link into an entity address key: the mentioning item, where it is
    stored, the key, and the rest of the row's place in the key's order, which a read
    past the row starts after."""

    namespace: str
    owner_uri: str
    end_key: int
    other_key: int
    asserter: str

    @property
    def place(self) -> tuple[int, int, str, str, str]:
        """The row's sort key after `org`, less the relation and direction every mention
        read fixes."""
        return (self.end_key, self.other_key, self.namespace, self.owner_uri, self.asserter)


_MENTION_COLUMNS: Final = "namespace, owner_uri, end_key, other_key, asserter"
# The live `mentions` links the request's label condition admits (`/*label*/`, filled by
# `label_scope.filled`), in `item_link_ends`' key order: ClickHouse reads in that order,
# and a row of a namespace the reader cannot read, or of a label set it lacks or under a
# removal it does not hold, which each link copies from its owner head, never fills a
# limit.
_MENTIONS_WHERE: Final = "relation = 'mentions' AND direction = 'in' AND removed = 0 AND /*label*/"
# A read in key order stops near its LIMIT only in blocks of one granule of
# `item_link_ends` (index_granularity 1024) and without buffering: by default each part's
# first block runs to max_block_size rows, about 65,000.
_ENDS_IN_ORDER: Final = " SETTINGS max_block_size = 1024, read_in_order_use_buffering = 0"
# The rows past a mention row's place (`MentionRow.place`), column by column, so the
# primary index starts the read there.
_PAST_MENTION: Final = after_key_sql(
    ("end_key", "other_key", "namespace", "owner_uri", "asserter"),
    ("UInt64", "UInt64", "String", "String", "String"),
)
# The mention rows into `{keys}` in key order, at most `{limit}`: from the keys' start,
# and past a row (`_PAST_MENTION`).
_MENTION_ENDS_FROM: Final = (
    f"SELECT {_MENTION_COLUMNS} FROM {ENDS_TABLE} FINAL WHERE org = {{org:String}} "
    "AND end_key IN {keys:Array(UInt64)}"
)
_MENTION_ENDS_ORDER: Final = (
    f" AND {_MENTIONS_WHERE} ORDER BY {_ARM_ORDER} LIMIT {{limit:UInt32}}{_ENDS_IN_ORDER}"
)
MENTION_ENDS: Final = _MENTION_ENDS_FROM + _MENTION_ENDS_ORDER
MENTION_ENDS_PAST: Final = f"{_MENTION_ENDS_FROM} AND {_PAST_MENTION}{_MENTION_ENDS_ORDER}"


def _mentions(rows: Sequence[Mapping[str, Any]]) -> list[MentionRow]:
    return [
        MentionRow(
            str(r["namespace"]),
            str(r["owner_uri"]),
            int(r["end_key"]),
            int(r["other_key"]),
            str(r["asserter"]),
        )
        for r in rows
    ]


async def mention_ends(
    org: str,
    keys: Sequence[int],
    targets: Sequence[str],
    *,
    limit: int,
    after: MentionRow | None = None,
    ch: _CHClient | None = None,
) -> list[MentionRow]:
    """The live `mentions` links into `keys` that the request's label condition over
    `targets` admits (their readable shadows' rows of the sets it reads among them), in
    key order past `after` (from the first with None), at most `limit`: one read, none
    for no key or no namespace."""
    if not keys or not targets:
        return []
    params: dict[str, Any] = {"org": org, "keys": sorted(set(keys)), "limit": limit}
    sql = MENTION_ENDS
    if after is not None:
        sql = MENTION_ENDS_PAST
        params |= after_key_params(after.place)
    sql = await label_scope.filled(sql, params, org=org, targets=targets)
    return _mentions(await (ch or _default_client()).query_all(sql, params=params))


def _row_position(row: MentionRow) -> RowPosition:
    """`row`'s place in its key's order, as an `_arm` reads on past it."""
    in_code = _DIRECTIONS.index("in")
    return RowPosition(
        "mentions", in_code, row.other_key, row.namespace, row.owner_uri, row.asserter
    )


async def mention_examples(
    org: str,
    keys: Sequence[int],
    targets: Sequence[str],
    *,
    per_key: int,
    after: Mapping[int, MentionRow] | None = None,
    ch: _CHClient | None = None,
) -> list[MentionRow]:
    """The same rows, at most `per_key` of each of `keys`, past its row in `after` (a key
    absent from it from its start): one `_arm` a key, so a key many items mention is read
    only to its own LIMIT; none for no key or no namespace."""
    if not keys or not targets:
        return []
    params: dict[str, Any] = {"org": org, "per_end": per_key}
    filters = await label_scope.filled(f" AND {_MENTIONS_WHERE}", params, org=org, targets=targets)
    rows = await _arm_rows(
        ch or _default_client(),
        sorted(set(keys)),
        {k: _row_position(r) for k, r in (after or {}).items()},
        _MENTION_COLUMNS,
        filters,
        params,
        _ENDS_IN_ORDER,
    )
    return _mentions(rows)


# --- The candidates of a `not_linked` filter ---------------------------------------------


@dataclass(frozen=True, slots=True)
class CandidateFilter:
    """The documents a `not_linked` filter reads as candidates: the live documents of
    `namespaces` that pass each search filter a document row answers as its chunks do. A
    filter left out here, or one a row answers more widely, keeps more candidates, never
    fewer than the search's legs read. A read of mirrors also takes the terms a mirror's
    discovery statements take (`source_tags`, and `access_keys` with `observed_tags`);
    none admits a copy, which the reader's check decides."""

    namespaces: tuple[str, ...]
    # Where the sources a source filter selected keep their documents, `(namespace,
    # tag)` each (`SourceSelection.homes`); empty = no such filter.
    source_homes: tuple[tuple[str, str], ...] = ()
    tags: TagFilter | None = None
    uri_prefixes: tuple[str, ...] = ()
    # The document's date (`dated_at`) and its creation time at its source.
    dated: DateRange | None = None
    created: DateRange | None = None
    # The kinds `dated` compares by their creation time when they record one.
    created_kinds: tuple[str, ...] = ()
    # A read of mirrors: the `source-id:` tags of the sources whose copies it keeps;
    # empty = no such term.
    source_tags: tuple[str, ...] = ()
    # A read of mirrors: the stored keys that may admit the reader
    # (`ReadPlan.discovery_keys`), a narrowing that admits nobody; None = no such term.
    access_keys: tuple[str, ...] | None = None
    # Beside `access_keys`: the tags of the observed sources whose copies the term keeps,
    # whose lists store no key (`ReadPlan.discovery_tags`); no term without the keys.
    observed_tags: tuple[str, ...] = ()


# A document's creation time as its source recorded it, NULL when it records none: the
# chunks carry the same metadata.
_CREATED: Final = source_fields.created_sql("metadata")


def _candidate_terms(f: CandidateFilter, params: dict[str, Any]) -> list[str]:
    """The terms of `f` beside its namespaces, each value bound in `params`."""
    where: list[str] = []
    if homes := documents.source_homes_term(params, f.source_homes):
        where.append(homes)
    if f.tags is not None:
        where.append(tag_where(f.tags, params))
    if prefixes := documents.prefix_term(params, f.uri_prefixes):
        where.append(prefixes)
    if f.source_tags:
        where.append("hasAny(tags, {w_source_tags:Array(String)})")
        params["w_source_tags"] = list(f.source_tags)
    if f.access_keys is not None:
        where.append(coarse_filter(params, f.access_keys, f.observed_tags))
    for side, op in (("since", ">="), ("until", "<=")):
        if f.dated is not None and (bound := getattr(f.dated, side)) is not None:
            # A document whose source records no date is dated by its write time, which
            # its chunks' differs from by moments: it passes. So does one of
            # `created_kinds` whose creation time passes, the date its chunks compare.
            arms = [f"dated_at {op} {{w_dated_{side}:DateTime}}", "dated_at = ingested_at"]
            if f.created_kinds:
                arms.append(
                    "(JSONExtractString(metadata, 'source_kind') IN {w_kinds:Array(String)} "
                    f"AND {_CREATED} {op} {{w_dated_{side}:DateTime}})"
                )
                params["w_kinds"] = list(f.created_kinds)
            where.append(f"({' OR '.join(arms)})")
            params[f"w_dated_{side}"] = bound
        if f.created is not None and (bound := getattr(f.created, side)) is not None:
            where.append(f"({_CREATED} IS NULL OR {_CREATED} {op} {{w_created_{side}:DateTime}})")
            params[f"w_created_{side}"] = bound
    return where


async def witness_candidates(
    org: str,
    f: CandidateFilter,
    *,
    after: tuple[str, str],
    n: int,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The next `n` candidates of `f` in key order after `after`, `(namespace,
    source_uri)`, with the columns a reader's check reads (`input_namespaces` judges a
    capped shadow's row, as the label condition here does): one key range of
    `loom.documents` under the request's label scope over `f.namespaces`, less the
    copies `exclude` leaves out (`copy_freshness.Withheld.sql`). Over mirrors, `f` names
    the sources whose copies the read keeps, the stored keys that may admit the reader and
    the observed sources whose copies store none. The read scans the namespaces by their
    names, so it holds the request's store figures back by its scope
    (`request_work.decided_scope`)."""
    if not f.namespaces:
        return []
    params: dict[str, Any] = {"org": org, "w_ns": after[0], "w_uri": after[1], "n": n}
    label = await request_work.decided_scope(org, f.namespaces)
    where = [
        "org = {org:String}",
        label_scope.namespaces_sql(label, params, prefix="wl"),
        "superseded_at IS NULL",
        after_named_sql(("namespace", "source_uri"), ("w_ns", "w_uri"), ("String", "String")),
        *_candidate_terms(f, params),
    ]
    if exclude is not None and (withheld := exclude(params)):
        where.append(withheld)
    return await (ch or _default_client()).query_all(
        "SELECT namespace, source_uri, tags, input_namespaces, label_set_id, reach_removed "
        f"FROM loom.documents FINAL WHERE {' AND '.join(where)} "
        "ORDER BY namespace, source_uri LIMIT {n:UInt32}",
        params=params,
    )

"""The statements of the org identity source on its own tables, `loom.org_identity_people`
and `loom.org_identity_groups`, and its reads of the org's rows of
`loom.knowledge_group_members` (namespace ''). Every insert is committed before it returns,
so the next read on any replica finds it; every read that decides what a turn or a
retirement writes runs past every write another replica committed. A read by a list of
hashes, addresses or group ids binds it a form field's worth at a time (`_in_parts`): one
page of a turn names up to 50,000 addresses. The keep-out read (`erased`), which runs
under the sources lease, binds its list in one statement instead."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Sequence
from datetime import datetime
from typing import Any

from server.core import ch_params
from server.core.ch import decision_reads, sequential_reads
from server.core.ch_writes import committed_insert_settings
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.group_cap import CAP_GROUP
from server.knowledge.domain.org_identity import (
    DIRECT_SOURCE_ID,
    ERASED,
    ORG_NAMESPACE,
    ORG_SOURCE_ID,
)
from server.knowledge.domain.sources import source_id_tag

PEOPLE = "loom.org_identity_people"
GROUPS = "loom.org_identity_groups"
MEMBERS = "loom.knowledge_group_members"
PEOPLE_COLUMNS = ("org", "address_sha256", "state", "has_account", "synced_at")
GROUP_COLUMNS = (
    "org",
    "group_id",
    "display_name",
    "emails",
    "member_groups",
    "complete",
    "synced_at",
)
# not a setting: the groups one turn's flattening reads, one past the turn's bound
TURN_GROUPS_MAX = 50_001
# not a setting: the groups one address matches for a source whose directory is
# authoritative; a directory gives an address to one group
GROUPS_PER_ADDRESS_MAX = 8


def _client(ch: _CHClient | None) -> _CHClient:
    return ch or _default_client()


Rows = list[dict[str, Any]]


async def _in_parts[T: (str, tuple[str, str])](
    values: Collection[T], read: Callable[[list[T]], Awaitable[Rows]]
) -> Rows:
    """Every row `read` answers, called with `values` sorted and each once, a part per bound
    parameter (`ch_params.chunks`): ClickHouse refuses a form field past
    `http_max_field_value_size`. The caller's read settings hold for every part."""
    rows: Rows = []
    for part in ch_params.chunks(sorted(set(values))):
        rows += await read(part)
    return rows


async def insert_people(rows: Sequence[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Write people rows, each whole, committed. A row without `version` takes the column's
    time-based default; an `erased` row carries the top version."""
    if rows:
        await _client(ch).insert(PEOPLE, list(rows), settings=committed_insert_settings())


async def insert_groups(rows: Sequence[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Write group rows, each whole, committed."""
    if rows:
        await _client(ch).insert(GROUPS, list(rows), settings=committed_insert_settings())


async def erased(org: str, hashes: Collection[str], *, ch: _CHClient | None = None) -> set[str]:
    """Of `hashes`, those an `erased` people row holds: a turn writes nothing for them. Read
    past every committed write; raises when it cannot be read. One statement, its list
    bound in as many parameters as it needs (`ch_params.one_of`): it runs under the
    sources lease, whose hold is bounded for a few statements."""
    wanted = sorted(set(hashes))
    if not wanted:
        return set()
    by_hash, params = ch_params.one_of("address_sha256", wanted, "hashes")
    with sequential_reads(), decision_reads():
        rows = await _client(ch).query_all(
            f"SELECT address_sha256 FROM {PEOPLE} FINAL WHERE org = {{org:String}} "
            f"AND {by_hash} AND state = {{erased:String}} LIMIT {{limit:UInt32}}",
            params={"org": org, **params, "erased": ERASED, "limit": len(wanted)},
        )
    return {str(r["address_sha256"]) for r in rows}


async def known(org: str, hashes: Collection[str], *, ch: _CHClient | None = None) -> set[str]:
    """Of `hashes`, those any people row holds, in any state. Raises when it cannot be
    read."""
    client = _client(ch)

    def read(part: list[str]) -> Awaitable[Rows]:
        return client.query_all(
            f"SELECT address_sha256 FROM {PEOPLE} FINAL WHERE org = {{org:String}} "
            "AND address_sha256 IN {hashes:Array(String)} LIMIT {limit:UInt32}",
            params={"org": org, "hashes": part, "limit": len(part)},
        )

    with decision_reads():
        rows = await _in_parts(hashes, read)
    return {str(r["address_sha256"]) for r in rows}


async def people_of(
    org: str, hashes: Collection[str], *, ch: _CHClient | None = None
) -> dict[str, dict[str, Any]]:
    """The people rows of `hashes` as they stand, by hash, read past every committed write."""
    client = _client(ch)

    def read(part: list[str]) -> Awaitable[Rows]:
        return client.query_all(
            f"SELECT {', '.join(PEOPLE_COLUMNS)}, version FROM {PEOPLE} FINAL "
            "WHERE org = {org:String} AND address_sha256 IN {hashes:Array(String)} "
            "LIMIT {limit:UInt32}",
            params={"org": org, "hashes": part, "limit": len(part)},
        )

    with sequential_reads(), decision_reads():
        rows = await _in_parts(hashes, read)
    return {str(r["address_sha256"]): r for r in rows}


async def unlisted_people(
    org: str, before: datetime, *, after: str, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Up to `limit` `active` or `deactivated` people rows that no turn listed since
    `before`, by hash after `after`: what a complete turn claimed at `before` retires."""
    with sequential_reads(), decision_reads():
        return await _client(ch).query_all(
            f"SELECT {', '.join(PEOPLE_COLUMNS)} FROM {PEOPLE} FINAL "
            "WHERE org = {org:String} AND state IN ('active', 'deactivated') "
            "AND synced_at < {before:DateTime64(3, 'UTC')} AND address_sha256 > {after:String} "
            "ORDER BY address_sha256 LIMIT {limit:UInt32}",
            params={"org": org, "before": before, "after": after, "limit": limit},
        )


async def turn_groups(
    org: str, synced_at: datetime, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The groups the turn claimed at `synced_at` listed, each with the ids of the groups it
    holds and whether its own members were read whole. Raises past the turn's bound."""
    with sequential_reads(), decision_reads():
        rows = await _client(ch).query_all(
            f"SELECT group_id, member_groups, complete FROM {GROUPS} FINAL "
            "WHERE org = {org:String} AND synced_at = {at:DateTime64(3, 'UTC')} "
            "ORDER BY group_id LIMIT {limit:UInt32}",
            params={"org": org, "at": synced_at, "limit": TURN_GROUPS_MAX},
        )
    if len(rows) >= TURN_GROUPS_MAX:
        raise RuntimeError("a turn listed more groups than one source holds")
    return rows


async def groups_by_email(
    org: str, emails: Collection[str], *, ch: _CHClient | None = None
) -> dict[str, set[str]]:
    """The directory groups each of `emails` (lower-cased) is an address of, at most
    `GROUPS_PER_ADDRESS_MAX` for one address, the lowest ids: a group no complete turn
    listed since names no address (`unlisted_groups`), so only an address the directory
    gives that many groups at once loses one. Raises when it cannot be read."""
    client = _client(ch)

    def read(part: list[str]) -> Awaitable[Rows]:
        return client.query_all(
            f"SELECT e AS email, group_id FROM {GROUPS} FINAL ARRAY JOIN emails AS e "
            "WHERE org = {org:String} AND e IN {emails:Array(String)} "
            "ORDER BY email, group_id LIMIT {per:UInt32} BY email",
            params={"org": org, "emails": part, "per": GROUPS_PER_ADDRESS_MAX},
        )

    with decision_reads():
        rows = await _in_parts(emails, read)
    out: dict[str, set[str]] = {}
    for r in rows:
        out.setdefault(str(r["email"]), set()).add(str(r["group_id"]))
    return out


async def unlisted_groups(
    org: str, before: datetime, *, after: str, limit: int, ch: _CHClient | None = None
) -> list[str]:
    """Up to `limit` ids of the group rows that still name an address or a held group and
    that no turn listed since `before`, after `after`: what a complete turn claimed at
    `before` empties."""
    with sequential_reads(), decision_reads():
        rows = await _client(ch).query_all(
            f"SELECT group_id FROM {GROUPS} FINAL WHERE org = {{org:String}} "
            "AND synced_at < {before:DateTime64(3, 'UTC')} "
            "AND (notEmpty(emails) OR notEmpty(member_groups)) AND group_id > {after:String} "
            "ORDER BY group_id LIMIT {limit:UInt32}",
            params={"org": org, "before": before, "after": after, "limit": limit},
        )
    return [str(r["group_id"]) for r in rows]


async def groups_of(
    org: str, group_ids: Collection[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The group rows of `group_ids` as they stand, every column, read past every
    committed write."""
    client = _client(ch)

    def read(part: list[str]) -> Awaitable[Rows]:
        return client.query_all(
            f"SELECT {', '.join(GROUP_COLUMNS)} FROM {GROUPS} FINAL WHERE org = {{org:String}} "
            "AND group_id IN {ids:Array(String)} LIMIT {limit:UInt32}",
            params={"org": org, "ids": part, "limit": len(part)},
        )

    with sequential_reads(), decision_reads():
        return await _in_parts(group_ids, read)


async def direct_members(
    org: str, groups: Collection[str], read_at: datetime, *, ch: _CHClient | None = None
) -> dict[str, list[str]]:
    """The own members of `groups` as the turn claimed at `read_at` stored them, by group:
    a group that turn did not store is left out. Read past every committed write."""
    client = _client(ch)

    def read(part: list[str]) -> Awaitable[Rows]:
        return client.query_all(
            f"SELECT `group`, members FROM {MEMBERS} FINAL WHERE org = {{org:String}} "
            "AND namespace = {ns:String} AND source_id = {sid:String} "
            "AND `group` IN {groups:Array(String)} AND NOT deleted "
            "AND read_at = {at:DateTime64(3, 'UTC')} LIMIT {limit:UInt32}",
            params={
                "org": org,
                "ns": ORG_NAMESPACE,
                "sid": DIRECT_SOURCE_ID,
                "groups": part,
                "at": read_at,
                "limit": len(part),
            },
        )

    with sequential_reads(), decision_reads():
        rows = await _in_parts(groups, read)
    return {str(r["group"]): [str(m) for m in r["members"]] for r in rows}


async def naming_keys(
    org: str,
    spellings: Collection[str],
    *,
    after: tuple[str, str],
    limit: int,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], int]:
    """Up to `limit` of the live org identity membership rows that name any of `spellings`
    (lower-cased, as members are stored), by (source_id, group) after `after`, each with
    how many members it holds, read past every committed write: a page of what a user
    erasure rewrites without them. Counts only, since a page of rows can hold millions of
    members: the erasure reads them whole a run at a time (`members_naming`). Paged, since
    an org key holds more than one source's groups while a replaced directory's sit beside
    the new one's."""
    names = sorted(set(spellings))
    if not names:
        return {}
    source_id, group = after
    with sequential_reads(), decision_reads():
        rows = await _client(ch).query_all(
            "SELECT source_id, `group`, length(members) AS size "
            f"FROM {MEMBERS} FINAL WHERE org = {{org:String}} AND namespace = {{ns:String}} "
            "AND source_id IN {sids:Array(String)} AND hasAny(members, {names:Array(String)}) "
            "AND (source_id, `group`) > ({after_sid:String}, {after_group:String}) "
            "ORDER BY source_id, `group` LIMIT {limit:UInt32}",
            params={
                "org": org,
                "ns": ORG_NAMESPACE,
                "sids": [ORG_SOURCE_ID, DIRECT_SOURCE_ID],
                "names": names,
                "after_sid": source_id,
                "after_group": group,
                "limit": limit,
            },
        )
    return {(str(r["source_id"]), str(r["group"])): int(r["size"]) for r in rows}


async def members_naming(
    org: str,
    spellings: Collection[str],
    keys: Collection[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The live org identity membership rows of `keys`, each a (source_id, group), every
    column, that still name any of `spellings`, read past every committed write: a run of
    a `naming_keys` page, read whole for the user erasure to rewrite."""
    names = sorted(set(spellings))
    if not names:
        return []
    client = _client(ch)

    def read(part: list[tuple[str, str]]) -> Awaitable[Rows]:
        return client.query_all(
            "SELECT org, namespace, source_id, `group`, name, members, read_at, deleted, version "
            f"FROM {MEMBERS} FINAL WHERE org = {{org:String}} AND namespace = {{ns:String}} "
            "AND (source_id, `group`) IN {keys:Array(Tuple(String, String))} "
            "AND hasAny(members, {names:Array(String)}) "
            "ORDER BY source_id, `group` LIMIT {limit:UInt32}",
            params={
                "org": org,
                "ns": ORG_NAMESPACE,
                "keys": part,
                "names": names,
                "limit": len(part),
            },
        )

    with sequential_reads(), decision_reads():
        return await _in_parts(keys, read)


async def evidence_matches(
    org: str,
    mirror: str,
    source_id: str,
    *,
    by_email: bool,
    limit: int,
    ch: _CHClient | None = None,
) -> tuple[list[tuple[str, str, str, int]], int]:
    """Each (group entry, directory group id, `id` or `email`, items) where an entry the
    access lists of the source's live copies in `mirror` name matches a directory group
    with a live row: by its stable id, and with `by_email` by one of its addresses, which
    takes the groups `groups_by_email` takes for it. `items` is how many copies name the
    entry. The most named first, at most `limit`, and how many matches in all. One
    statement that matches before it cuts, so a match the copies name rarely is counted,
    and neither the entries nor the directory's groups leave the store."""
    # The over-cap row names the readers past the cap, not a group.
    live = (
        f"SELECT `group` FROM {MEMBERS} FINAL WHERE org = {{org:String}} "
        "AND namespace = {ns:String} AND source_id = {sid:String} "
        "AND `group` != {cap_group:String} AND NOT deleted"
    )
    matching = f"SELECT `group` AS entry, `group` AS gid, 'id' AS how FROM ({live})"
    if by_email:
        # An address that is its group's own id matches by id already.
        matching += (
            " UNION ALL SELECT entry, gid, 'email' AS how FROM (SELECT e AS entry, "
            f"group_id AS gid FROM {GROUPS} FINAL ARRAY JOIN emails AS e "
            "WHERE org = {org:String} ORDER BY entry, gid LIMIT {per:UInt32} BY entry) "
            f"WHERE entry != gid AND gid IN ({live})"
        )
    # No label condition: no labelled row reaches a mirror. Only `knowledge.upsert` computes a
    # label, and every other write keeps the label of the row it copies. The two writes that
    # choose a namespace, `knowledge.upsert` and `knowledge.move`, store in the one the call
    # names (an upsert also in its derived shadow), and the gate refuses every call that
    # names a mirror.
    rows = await _client(ch).query_all(
        "SELECT entry, gid, how, items, count() OVER () AS matched "
        "FROM (SELECT g AS entry, count() AS items FROM loom.documents FINAL "
        "ARRAY JOIN arrayDistinct(JSONExtract(access_json, 'groups', 'Array(String)')) AS g "
        "WHERE org = {org:String} AND namespace = {mirror:String} AND superseded_at IS NULL "
        "AND has(tags, {tag:String}) AND access_json != '' GROUP BY g) "
        f"INNER JOIN ({matching}) USING (entry) "
        "ORDER BY items DESC, entry, gid LIMIT {limit:UInt32}",
        params={
            "org": org,
            "mirror": mirror,
            "tag": source_id_tag(source_id),
            "ns": ORG_NAMESPACE,
            "sid": ORG_SOURCE_ID,
            "cap_group": CAP_GROUP,
            "per": GROUPS_PER_ADDRESS_MAX,
            "limit": limit,
        },
    )
    matches = [(str(r["entry"]), str(r["gid"]), str(r["how"]), int(r["items"])) for r in rows]
    return matches, int(rows[0]["matched"]) if rows else 0


async def evidence_counts(
    org: str,
    mirror: str,
    source_id: str,
    pairs: Sequence[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], tuple[int, int]]:
    """For each (group entry, directory group id) of `pairs`, by the pair: how many members
    the directory group's live flattened row names, and how many of them the source's own
    live row of the entry does not. A pair whose directory group has no live row is left
    out. Counts only: no member leaves the store. Both rows hold each member once, so the
    added count is the directory's members less the hashed intersection. A part's ids and
    entries are each no wider than its pairs, so they fit a field too."""
    client = _client(ch)

    def read(part: list[tuple[str, str]]) -> Awaitable[Rows]:
        return client.query_all(
            "SELECT p.entry AS entry, p.gid AS gid, length(o.members) AS members, "
            "length(o.members) - length(arrayIntersect(o.members, s.members)) AS added "
            "FROM (SELECT tupleElement(pair, 1) AS entry, tupleElement(pair, 2) AS gid "
            "FROM (SELECT arrayJoin({pairs:Array(Tuple(String, String))}) AS pair)) AS p "
            f"INNER JOIN (SELECT `group` AS gid, members FROM {MEMBERS} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND source_id = {sid:String} "
            "AND `group` IN {gids:Array(String)} AND NOT deleted) AS o ON o.gid = p.gid "
            f"LEFT JOIN (SELECT `group` AS entry, members FROM {MEMBERS} FINAL "
            "WHERE org = {org:String} AND namespace = {mirror:String} "
            "AND source_id = {source:String} AND `group` IN {entries:Array(String)} "
            "AND NOT deleted) AS s ON s.entry = p.entry "
            "LIMIT {limit:UInt32}",
            params={
                "org": org,
                "ns": ORG_NAMESPACE,
                "sid": ORG_SOURCE_ID,
                "mirror": mirror,
                "source": source_id,
                "pairs": part,
                "gids": sorted({gid for _, gid in part}),
                "entries": sorted({entry for entry, _ in part}),
                "limit": len(part),
            },
        )

    rows = await _in_parts(pairs, read)
    return {(str(r["entry"]), str(r["gid"])): (int(r["members"]), int(r["added"])) for r in rows}


__all__ = [
    "GROUPS",
    "GROUPS_PER_ADDRESS_MAX",
    "GROUP_COLUMNS",
    "MEMBERS",
    "PEOPLE",
    "PEOPLE_COLUMNS",
    "TURN_GROUPS_MAX",
    "direct_members",
    "erased",
    "evidence_counts",
    "evidence_matches",
    "groups_by_email",
    "groups_of",
    "insert_groups",
    "insert_people",
    "known",
    "members_naming",
    "naming_keys",
    "people_of",
    "turn_groups",
    "unlisted_groups",
    "unlisted_people",
]

"""The statements and rows of a content shard's access groups, and the head check's access
and withholding terms (docs/architecture/content-shards.md#access-groups). Each statement
runs on the shard's client (`ch.ContentShardClient`) and starts with its marker."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Final
from uuid import UUID

from server.core import ch, ch_params, governance_journal
from server.knowledge.domain.access_groups import (
    AccessScope,
    Group,
    Interned,
    Member,
    StoredList,
)
from server.knowledge.domain.assigned_source import COPY_ADDRESSES, copy_source_sql
from server.knowledge.domain.sources import SOURCE_TAG_PREFIX

# The `pass_sets` kind of the groups a compaction pass found unreferenced: the record its
# next run reads (`unreferenced`).
RECORD_KIND: Final = "access_group"
# not a setting: design §6.4's day between the two passes that must both find a group
# unreferenced, which covers a batch that interned it and has not yet inserted its heads
PASSES_APART: Final = timedelta(days=1)

_LARGEST = (
    "/* content:access_largest_index */ SELECT max(group_index) AS largest, count() AS n "
    "FROM access_groups WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND bucket = {bucket:UInt16}"
)


def _indexes(groups: str) -> str:
    return (
        "/* content:access_group_indexes */ SELECT hex(access_group) AS group_hex, "
        "min(group_index) AS group_index "
        "FROM access_groups WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        f"AND {groups} AND bucket = {{bucket:UInt16}} GROUP BY access_group"
    )


def _lists(groups: str) -> str:
    # A group's list is the same in every bucket's row: one row per group.
    return (
        "/* content:access_group_lists */ SELECT hex(access_group) AS group_hex, "
        "any(source_id) AS source_id, "
        "any(access_json) AS access_json, max(namespace_wide) AS namespace_wide "
        "FROM access_groups WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        f"AND {groups} GROUP BY access_group"
    )


def _members(term: str) -> str:
    # `term` keeps the rows of some groups, or of some principals.
    return (
        "/* content:access_group_members */ SELECT hex(access_group) AS group_hex, "
        "hex(principal) AS principal_hex, max(fetch_only) AS fetch_only "
        "FROM access_members WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        f"AND {term} GROUP BY access_group, principal ORDER BY access_group, principal"
    )


def _holding(sources: str, principals: str) -> str:
    # Every index each bucket gave a group of `sources`, or a group naming `principals`.
    return (
        "/* content:access_groups_holding */ SELECT DISTINCT hex(access_group) AS group_hex, "
        "group_index, source_id, namespace_wide FROM access_groups "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        f"AND ({sources} OR access_group IN (SELECT access_group FROM access_members "
        f"WHERE org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}} AND {principals}))"
    )


# Any head row stored, of any state, keeps its group: a live or retained version's, and one
# a merge has yet to replace, which only keeps a group longer.
_UNREFERENCED_NOW = (
    "/* content:access_unreferenced_now */ SELECT hex(access_group) AS group_hex FROM ("
    "SELECT access_group, 0 AS headed FROM access_groups "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "UNION ALL SELECT access_group, 1 AS headed FROM heads "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}) "
    "GROUP BY access_group HAVING max(headed) = 0 ORDER BY access_group LIMIT {limit:UInt32}"
)
_RECORDED = (
    "SELECT doc_key FROM pass_sets WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND run = {run:UInt64} AND kind = {kind:String}"
)
_UNREFERENCED = (
    "/* content:access_unreferenced */ SELECT DISTINCT hex(doc_key) AS group_hex FROM pass_sets "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND run = {run:UInt64} "
    "AND kind = {kind:String} AND ins_time <= {before:DateTime64(3)} "
    "AND doc_key NOT IN (SELECT access_group FROM heads WHERE org_id = {org_id:UInt64} "
    f"AND ns_id = {{ns_id:UInt64}} AND access_group IN ({_RECORDED})) "
    "AND doc_key IN (SELECT access_group FROM access_groups WHERE org_id = {org_id:UInt64} "
    f"AND ns_id = {{ns_id:UInt64}} AND access_group IN ({_RECORDED})) "
    "ORDER BY group_hex LIMIT {limit:UInt32}"
)


# Each namespace's newest record at or before a time, by the run that wrote it: run numbers
# are drawn at random, so the newest is the latest `ins_time`.
_RECORDS = (
    "/* content:access_records */ SELECT org_id, ns_id, argMax(run, ins_time) AS run "
    "FROM pass_sets WHERE kind = {kind:String} AND ins_time <= {before:DateTime64(3)} "
    "GROUP BY org_id, ns_id"
)
# The tables a deleted group leaves: its rows of each writer bucket and its members.
_GROUP_TABLES: Final = ("access_groups", "access_members")


def _key(org_id: int, ns_id: int) -> dict[str, Any]:
    return {"org_id": org_id, "ns_id": ns_id}


# The parameter and the type of each column `_one_of` binds a list of.
_BOUND: Final = {
    "access_group": ("groups", "FixedString(16)"),
    "principal": ("principals", "FixedString(16)"),
    "source_id": ("sources", "UUID"),
}


def _one_of(params: dict[str, Any], values: Collection[Any], column: str = "access_group") -> str:
    """`column` is one of `values`, group ids by default: a batch, a page of candidates or a
    rebuild may hold more of them than one form field carries, so they take as many
    parameters as they need."""
    name, of = _BOUND[column]
    term, bound = ch_params.one_of(column, sorted(set(values)), name, of=of)
    params.update(bound)
    return term


def _group(row: dict[str, Any]) -> bytes:
    """A group id as a statement reads it: hex, which every client hands back alike."""
    return bytes.fromhex(str(row["group_hex"]))


async def largest_index(
    client: ch.ContentShardClient, org_id: int, ns_id: int, bucket: int
) -> int | None:
    """The largest index writer bucket `bucket` issued in namespace `ns_id` on this shard,
    None for none: what a writer reads when it takes the bucket's lease, and interns above,
    so a restart or a take never issues an index twice. One read of the namespace's
    `access_groups` rows."""
    rows = await client.query_all(
        _LARGEST,
        {**_key(org_id, ns_id), "bucket": bucket},
    )
    return int(rows[0]["largest"]) if rows and int(rows[0]["n"]) else None


async def stored_indexes(
    client: ch.ContentShardClient, org_id: int, ns_id: int, bucket: int, groups: Collection[bytes]
) -> dict[bytes, int]:
    """Of `groups`, those writer bucket `bucket` already interned, with its index for each,
    which interning keeps."""
    if not groups:
        return {}
    params = {**_key(org_id, ns_id), "bucket": bucket}
    rows = await client.query_all(
        _indexes(_one_of(params, groups)),
        params,
    )
    return {_group(r): int(r["group_index"]) for r in rows}


async def lists(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    groups: Collection[bytes],
    *,
    settings: dict[str, Any] | None = None,
) -> dict[bytes, StoredList]:
    """The stored list of each of `groups` the namespace holds; a group it does not hold is
    left out, and admits nobody."""
    if not groups:
        return {}
    params = _key(org_id, ns_id)
    rows = await client.query_all(_lists(_one_of(params, groups)), params, settings=settings)
    return {
        _group(r): StoredList(
            UUID(str(r["source_id"])), str(r["access_json"]), bool(r["namespace_wide"])
        )
        for r in rows
    }


def _members_by_group(rows: Iterable[dict[str, Any]]) -> dict[bytes, list[Member]]:
    found: dict[bytes, list[Member]] = {}
    for r in rows:
        found.setdefault(_group(r), []).append(
            Member(bytes.fromhex(str(r["principal_hex"])), bool(r["fetch_only"]))
        )
    return found


async def stored_groups(
    client: ch.ContentShardClient, org_id: int, ns_id: int, groups: Collection[bytes]
) -> dict[bytes, Group]:
    """Each of `groups` the namespace holds, as its writer interned it: its source, list and
    members, which never change once interned. A batch that codes a version whose group no
    entry of it carries interns that group again from these. A group the namespace does not
    hold is left out. Both reads are by key, with `ch.SHARD_KEYED_READ`."""
    found = await lists(client, org_id, ns_id, groups, settings=ch.SHARD_KEYED_READ)
    if not found:
        return {}
    params = _key(org_id, ns_id)
    rows = await client.query_all(
        _members(_one_of(params, found)), params, settings=ch.SHARD_KEYED_READ
    )
    members = _members_by_group(rows)
    return {
        gid: Group(gid, s.source_id, s.access_json, s.namespace_wide, tuple(members.get(gid, ())))
        for gid, s in found.items()
    }


async def groups_holding(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    *,
    sources: Collection[UUID],
    principals: Collection[bytes],
) -> list[tuple[Group, int]]:
    """The groups a bitmap row of principal 0 or `ALL` under one of `sources`, or of one of
    `principals`, can hold, with each index a bucket gave them: every group of `sources`,
    and every group naming one of `principals`, each with its members among `principals`.
    What a bitmap rebuild recomputes those rows from."""
    params = _key(org_id, ns_id)
    of_sources = _one_of(params, sources, "source_id")
    naming = _one_of(params, principals, "principal")
    rows = await client.query_all(_holding(of_sources, naming), params)
    params = _key(org_id, ns_id)
    members = _members_by_group(
        await client.query_all(_members(_one_of(params, principals, "principal")), params)
    )
    return [
        (
            Group(
                _group(r),
                UUID(str(r["source_id"])),
                namespace_wide=bool(r["namespace_wide"]),
                members=tuple(members.get(_group(r), ())),
            ),
            int(r["group_index"]),
        )
        for r in rows
    ]


async def unreferenced_now(
    client: ch.ContentShardClient, org_id: int, ns_id: int, *, limit: int
) -> list[bytes]:
    """Up to `limit` of the namespace's groups that no head row references now: what a
    compaction pass records (`record_rows`) for its next run to check again."""
    rows = await client.query_all(
        _UNREFERENCED_NOW,
        {**_key(org_id, ns_id), "limit": limit},
    )
    return [_group(r) for r in rows]


def record_rows(
    org_id: int, ns_id: int, run: int, groups: Iterable[bytes], *, org: str, namespace: str
) -> list[dict[str, Any]]:
    """The `pass_sets` rows that record `groups` as unreferenced by compaction run `run`,
    each group in `doc_key`."""
    return [
        {
            **_key(org_id, ns_id),
            "run": run,
            "kind": RECORD_KIND,
            "doc_key": group,
            "content_version": 0,
            "org": org,
            "namespace": namespace,
        }
        for group in groups
    ]


async def unreferenced(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    *,
    record: int,
    now: datetime,
    limit: int,
) -> list[bytes]:
    """Up to `limit` groups the compaction pass may delete with their members: those the
    run `record` found unreferenced at least `PASSES_APART` before `now` that the namespace
    still holds and no head row references now. A group a head referenced at either pass
    stays."""
    rows = await client.query_all(
        _UNREFERENCED,
        {
            **_key(org_id, ns_id),
            "run": record,
            "kind": RECORD_KIND,
            "before": now - PASSES_APART,
            "limit": limit,
        },
    )
    return [_group(r) for r in rows]


async def records(client: ch.ContentShardClient, before: datetime) -> dict[tuple[int, int], int]:
    """Each namespace's newest record of unreferenced groups (`record_rows`) written at or
    before `before`: the run number of the compaction run that wrote it."""
    rows = await client.query_all(_RECORDS, {"kind": RECORD_KIND, "before": before})
    return {(int(r["org_id"]), int(r["ns_id"])): int(r["run"]) for r in rows}


async def insert_record(client: ch.ContentShardClient, rows: Sequence[Mapping[str, Any]]) -> None:
    if rows:
        await client.insert("pass_sets", [dict(r) for r in rows])


async def drop_record(client: ch.ContentShardClient, run: int) -> None:
    """Drop the partition of `pass_sets` that record `run` wrote, which is not a mutation. A
    partition id is the run number, which a statement cannot bind: it is an int, written
    in."""
    await client.execute(
        f"/* content:access_record_done */ ALTER TABLE pass_sets DROP PARTITION {int(run)}"
    )


async def indexes_of(
    client: ch.ContentShardClient, org_id: int, ns_id: int, groups: Collection[bytes]
) -> set[int]:
    """The indexes the namespace's writer buckets gave `groups`."""
    params = _key(org_id, ns_id)
    term = _one_of(params, groups)
    rows = await client.query_all(
        "/* content:access_group_indexes */ SELECT DISTINCT group_index FROM access_groups "
        f"WHERE org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}} AND {term}",
        params,
    )
    return {int(r["group_index"]) for r in rows}


async def delete(
    client: ch.ContentShardClient, org_id: int, ns_id: int, groups: Collection[bytes]
) -> None:
    """Delete `groups` of the namespace with their members, one delete a table, under the
    housekeeping path `knowledge.group_deletion`: a batch that references one writes its
    rows again."""
    params = _key(org_id, ns_id)
    term = _one_of(params, groups)
    with governance_journal.not_journalled("knowledge.group_deletion"):
        for table in _GROUP_TABLES:
            await client.execute(
                f"/* content:access_group_delete */ DELETE FROM {table} "
                f"WHERE org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}} AND {term}",
                params,
                form_params=True,
            )


def group_rows(
    org_id: int, ns_id: int, bucket: int, interned: Interned, *, org: str, namespace: str
) -> list[dict[str, Any]]:
    """The `access_groups` row of writer bucket `bucket` for every group a batch references,
    stored or not: the writer inserts them all, so a batch that lands after a group's
    deletion restores it, and ReplacingMergeTree keeps one."""
    return [
        {
            **_key(org_id, ns_id),
            "access_group": g.id,
            "bucket": bucket,
            "group_index": interned.indexes[g.id],
            "source_id": g.source_id,
            "access_json": g.access_json,
            "namespace_wide": int(g.namespace_wide),
            "org": org,
            "namespace": namespace,
        }
        for g in interned.groups
    ]


def member_rows(
    org_id: int, ns_id: int, interned: Interned, *, org: str, namespace: str
) -> list[dict[str, Any]]:
    """The `access_members` rows of every group a batch references, stored or not."""
    return [
        {
            **_key(org_id, ns_id),
            "access_group": g.id,
            "principal": m.principal,
            "source_id": g.source_id,
            "fetch_only": int(m.fetch_only),
            "org": org,
            "namespace": namespace,
        }
        for g in interned.groups
        for m in g.members
    ]


def access_sql(
    params: dict[str, Any],
    scope: AccessScope,
    *,
    org_id: int,
    groups: str,
    heads: str = "h",
    fetch: bool = False,
    shown: Collection[UUID] = (),
) -> str:
    """The head check's access term over the heads row `heads`: its group names one of the
    caller's principals, or is a namespace-wide group of an ordinary namespace. `groups` is
    the statement's subquery of its candidates' groups. Fetch-only rows count for a fetch
    (`fetch`), and for search and listing in the groups of the sources of `shown`. Values
    bound in `params`."""
    params.update(ag_org=org_id, ag_ns=sorted(scope.terms))
    # A reader in thousands of groups has more principals than one form field holds.
    principal, bound = ch_params.one_of(
        "principal", sorted(scope.principals), "ag_principals", of="FixedString(16)"
    )
    params.update(bound)
    counted = ""
    if not fetch and shown:
        params["ag_shown"] = sorted(shown)
        counted = " AND (fetch_only = 0 OR source_id IN {ag_shown:Array(UUID)})"
    elif not fetch:
        counted = " AND fetch_only = 0"
    named = (
        f"({heads}.ns_id, {heads}.access_group) IN (SELECT ns_id, access_group "
        "FROM access_members WHERE org_id = {ag_org:UInt64} AND ns_id IN {ag_ns:Array(UInt64)} "
        f"AND access_group IN ({groups}) "
        f"AND {principal}{counted})"
    )
    wide = sorted(scope.ordinary & scope.terms.keys())
    if not wide:
        return f"{heads}.org_id = {{ag_org:UInt64}} AND {named}"
    params["ag_wide"] = wide
    namespace_wide = (
        f"({heads}.ns_id, {heads}.access_group) IN (SELECT ns_id, access_group "
        "FROM access_groups WHERE org_id = {ag_org:UInt64} AND ns_id IN {ag_wide:Array(UInt64)} "
        f"AND access_group IN ({groups}) AND namespace_wide = 1)"
    )
    return f"{heads}.org_id = {{ag_org:UInt64}} AND ({named} OR {namespace_wide})"


def withheld_sql(params: dict[str, Any], scope: AccessScope, *, heads: str = "h") -> str:
    """The head check's withholding term over the heads row `heads`, main's
    `Withheld.hides_address` on its address and tags; '' when nothing is withheld. Values
    bound in `params`."""
    terms = scope.terms
    pairs = sorted((ns, s) for ns, t in terms.items() for s in t.copy_sources)
    unread = sorted(ns for ns, t in terms.items() if t.copies)
    tagged = sorted((ns, tag) for ns, t in terms.items() for tag in t.tags)
    unread_native = sorted(ns for ns, t in terms.items() if t.any_source_tag)
    copy, native = [], []
    if pairs:
        source = copy_source_sql(params, start="wh_start", column=f"{heads}.source_uri")
        term, bound = ch_params.one_of(
            f"({heads}.ns_id, {source})", pairs, "wh_pairs", of="Tuple(UInt64, String)"
        )
        params.update(bound)
        copy.append(term)
    if unread:
        params["wh_unread"] = unread
        copy.append(f"{heads}.ns_id IN {{wh_unread:Array(UInt64)}}")
    if tagged:
        term, bound = ch_params.one_of(
            f"({heads}.ns_id, t)", tagged, "wh_tagged", of="Tuple(UInt64, String)"
        )
        params.update(bound)
        native.append(f"arrayExists(t -> {term}, {heads}.tags)")
    if unread_native:
        params.update(wh_unread_native=unread_native, wh_source=SOURCE_TAG_PREFIX)
        native.append(
            f"{heads}.ns_id IN {{wh_unread_native:Array(UInt64)}} "
            f"AND arrayExists(t -> startsWith(t, {{wh_source:String}}), {heads}.tags)"
        )
    if not copy and not native:
        return ""
    params["wh_copies"] = COPY_ADDRESSES
    is_copy = f"startsWith({heads}.source_uri, {{wh_copies:String}})"
    held = []
    if copy:
        held.append(f"{is_copy} AND ({' OR '.join(copy)})")
    if native:
        held.append(f"NOT {is_copy} AND ({' OR '.join(native)})")
    return "NOT (" + " OR ".join(f"({h})" for h in held) + ")"

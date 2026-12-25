"""The access groups' fault case (cases.py), run in a child under the cell's own environment
(child.py `access`) against the run's shard containers. The case answers the invariant it
judges and the problems it found, which the runner reports as violations.

stale-principals-cache  a reader's principals kept from before two revocations: the head
                        check refuses the row whose list no longer names the reader, and
                        main's check, which reads its group evidence on every call, refuses
                        the mirrored row whose group membership was revoked; nothing is
                        admitted
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from scripts.gates.testsupport.fault_gate import directory_cases
from server.auth.reader_identity import ReaderIdentity
from server.core import ch, content_directory, content_placement, pg
from server.core.naming import new_mirror_name
from server.knowledge.app import access_scope, source_access
from server.knowledge.domain import access_groups as groups
from server.knowledge.domain.access_groups import (
    AccessScope,
    HeadTerms,
    MirroredCopy,
    SourceTraits,
)
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import access_groups as store
from server.knowledge.store import group_members, mirrors, sources

ORG = "fg-access"
ANA = ReaderIdentity("ana", frozenset({"ana@fg.example"}), frozenset({"fg.example"}))
# The candidates' groups in the case's statement: every head's.
_CANDIDATES = "SELECT access_group FROM heads"


async def _source(mirror: str, at: datetime) -> KnowledgeSource:
    """A mirrored source with a current listing, in a namespace of its own, so a run on
    stores an earlier run wrote finds its namespace with no other mirror."""
    namespace, name = f"docs-{mirror[-6:]}", f"drive-{mirror[-6:]}"
    await sources.insert_source(
        KnowledgeSource(
            org=ORG,
            namespace=namespace,
            name=name,
            kind="gdrive",
            source_id=str(uuid4()),
            created_at=at,
            items=[{"type": "file", "id": "fault-gate-file"}],
            access=MIRRORED_ACCESS,
            active=True,
        )
    )
    await mirrors.add_mirror(ORG, namespace, mirror)
    src = await sources.get_source(ORG, namespace, name)
    assert isinstance(src, KnowledgeSource), src
    await mirrors.record_listing(ORG, mirror, src.source_id, src.name, at)
    return src


async def _members(src: KnowledgeSource, mirror: str, emails: list[str], at: datetime) -> None:
    keyed = KnowledgeSource(
        org=ORG,
        namespace=src.namespace,
        name=src.name,
        kind="gdrive",
        source_id=src.source_id,
        mirror=mirror,
    )
    version = await group_members.version_for(ORG, mirror, src.source_id)
    await group_members.insert([group_members.membership_row(keyed, "eng", emails, at, version)])


async def _write(client: Any, rows: dict[str, list[Any]]) -> None:
    for table, found in rows.items():
        if found:
            await client.insert(table, found)


async def _intern(
    client: Any, entry: content_directory.Entry, batch: list[groups.Group]
) -> groups.Interned:
    largest = await store.largest_index(client, entry.org_id, entry.ns_id, 0)
    stored = await store.stored_indexes(client, entry.org_id, entry.ns_id, 0, [g.id for g in batch])
    interned = groups.intern(batch, bucket=0, stored=stored, largest=largest)
    names = {"org": entry.org, "namespace": entry.namespace}
    rows = {
        "access_groups": store.group_rows(entry.org_id, entry.ns_id, 0, interned, **names),
        "access_members": store.member_rows(entry.org_id, entry.ns_id, interned, **names),
    }
    await _write(client, rows)
    return interned


async def _head(
    client: Any, entry: content_directory.Entry, doc: int, group: bytes, version: int
) -> None:
    row = {
        "org_id": entry.org_id,
        "ns_id": entry.ns_id,
        "doc_key": doc.to_bytes(16, "big"),
        "content_version": 1,
        "head_version": version,
        "state": "live",
        "org": entry.org,
        "namespace": entry.namespace,
        "writer_bucket": 0,
        "source_uri": f"fault-gate:{doc}",
        "access_group": group,
    }
    await _write(client, {"heads": [row]})


async def _admitted(
    client: Any, entry: content_directory.Entry, src: KnowledgeSource, principals: frozenset[bytes]
) -> tuple[set[int], set[int]]:
    """The documents whose heads the head check passes for `principals`, and of those the
    ones main's check admits as it reads its evidence now."""
    params: dict[str, Any] = {}
    scope = AccessScope(principals, {entry.ns_id: HeadTerms()})
    where = store.access_sql(params, scope, org_id=entry.org_id, groups=_CANDIDATES, fetch=True)
    rows = await client.query_all(
        "SELECT hex(h.doc_key) AS doc, hex(h.access_group) AS g, h.access_checked_at AS at "
        f"FROM heads AS h FINAL WHERE h.ns_id = {{ns:UInt64}} AND {where}",
        {**params, "ns": entry.ns_id},
    )
    passed = {int(r["doc"], 16): MirroredCopy(bytes.fromhex(r["g"]), r["at"]) for r in rows}
    lists = await access_scope.group_lists(
        client, entry.org_id, entry.ns_id, [c.group for c in passed.values()]
    )
    plan = await source_access.probe_plan(src, ANA, await source_access.registration(src))
    copies = {doc.to_bytes(16, "big"): copy for doc, copy in passed.items()}
    kept = await access_scope.mirror_admitted(plan, entry.namespace, copies, lists, shown=False)
    return set(passed), {int.from_bytes(doc, "big") for doc in kept}


async def stale_principals_cache(shards: Mapping[str, int]) -> list[str]:
    problems: list[str] = []
    at = datetime.now(UTC).replace(microsecond=0)
    mirror = new_mirror_name()
    async with pg.transaction() as conn:
        made = await content_directory.place(conn, ORG, [mirror], shard=shards["pooled-1"])
    await content_placement.insert_placement(made)
    entry = made[0]
    client = await content_directory.client(shards["pooled-1"])
    src = await _source(mirror, at)
    await _members(src, mirror, ["ana@fg.example"], at)
    source, plain = UUID(src.source_id), SourceTraits()
    named = groups.list_group(entry.ns_id, source, AccessList(emails=("ana@fg.example",)), plain)
    by_group = groups.list_group(entry.ns_id, source, AccessList(groups=("eng",)), plain)
    other = groups.list_group(entry.ns_id, source, AccessList(emails=("bob@fg.example",)), plain)
    await _intern(client, entry, [named, by_group])
    await _head(client, entry, 1, named.id, 1)
    await _head(client, entry, 2, by_group.id, 1)
    # The principals a cache keeps from before the revocations.
    kept = await access_scope.reader_principals(ORG, ANA)
    if (await _admitted(client, entry, src, kept))[1] != {1, 2}:
        problems.append("setup: the reader was not admitted to both rows before the revocations")
    # The revocations: the first list narrowed away from the reader, who leaves the group.
    await _intern(client, entry, [other])
    await _head(client, entry, 1, other.id, 2)
    await _members(src, mirror, [], datetime.now(UTC).replace(microsecond=0))
    passed, found = await _admitted(client, entry, src, kept)
    # Before main's check: the narrowed list's group names bob alone.
    if 1 in passed:
        problems.append("the head check passed a row whose list no longer names the reader")
    if 2 not in passed:
        problems.append("setup: the head check refused the row of the group the reader left")
    if found:
        problems.append(f"rows {sorted(found)} were admitted with principals from before")
    return problems


# Case -> (the invariant it judges, its run).
CASES: Mapping[str, tuple[str, Callable[[Mapping[str, int]], Awaitable[list[str]]]]] = {
    "stale-principals-cache": ("I3", stale_principals_cache),
}


async def run(payload: Mapping[str, Any]) -> dict[str, Any]:
    """child.py's `access`: the case `payload["case"]` on the shards `payload["shards"]`
    names (container name -> port)."""
    invariant, case = CASES[str(payload["case"])]
    # The cell's ClickHouse holds the source's listing and its group memberships.
    client = ch.get_client()
    await client.connect()
    try:
        ports = {str(k): int(v) for k, v in payload["shards"].items()}
        # The shard containers as the directory cases register them, once.
        shards = await directory_cases.register_shards(ports)
        return {"invariant": invariant, "problems": await case(shards)}
    finally:
        await ch.disconnect_content_shard_clients()
        await client.disconnect()
        await pg.close_pool()

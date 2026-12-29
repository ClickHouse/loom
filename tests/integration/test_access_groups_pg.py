"""Access groups on content shards under the Postgres authority, on a Postgres database and
ClickHouse shard databases of the test's own (LOOM_PG_DSN, LOOM_CH_*)
(docs/architecture/content-shards.md#access-groups). The head check's access and withholding
terms run in a test statement over the shard's tables, since the served read paths come with
the shard search: a narrowing writes one head row and the removed reader fails the next
statement, while the version's segments and vectors stay; a group passes for its readers as
soon as its rows land; stale permission evidence admits nobody in the mirror until a listing
completes and dates the source's feed; a switched source's copies stay withheld by their
source id after its name is reused, until the retirement runs; two orgs on one pooled shard
never match each other's rows; and a reader in more upstream groups than
`knowledge_identity_max_groups_per_reader` carries every one."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from server.auth.reader_identity import ReaderIdentity
from server.core import ch, content_directory, content_placement, pg
from server.core.naming import new_mirror_name
from server.knowledge.app import access_scope, copy_freshness, source_access
from server.knowledge.domain import access_groups as groups
from server.knowledge.domain.access_groups import GROUP_ZERO, NIL_SOURCE, AccessScope
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.assigned_source import assigned_prefix
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import access_groups as store
from server.knowledge.store import (
    group_members,
    mirrors,
    permission_feeds,
    source_retirements,
    sources,
)
from server.knowledge.store.source_retirements import ACCESS_CHANGED, Retirement
from server.settings import settings
from tests.integration._content_shards import Shards, own_shards
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ANA = ReaderIdentity("ana", frozenset({"ana@example.com"}), frozenset({"example.com"}))
BOB = ReaderIdentity("bob", frozenset({"bob@example.com"}), frozenset({"example.com"}))
# The candidates' groups in the test statement: every head's.
CANDIDATES = "SELECT access_group FROM heads"


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    async with own_shards(monkeypatch) as found:
        client = ch.get_client()
        await client.connect()
        access_scope.reset()
        try:
            yield found
        finally:
            access_scope.reset()
            await client.disconnect()


async def _placed(org: str, namespace: str, shard: int) -> tuple[content_directory.Entry, Any]:
    async with pg.transaction() as conn:
        made = await content_directory.place(conn, org, [namespace], shard=shard)
    await content_placement.insert_placement(made)
    return made[0], await content_directory.writer_client(shard)


async def _intern(
    client: Any, entry: content_directory.Entry, found: Iterable[groups.Group], bucket: int = 0
) -> None:
    largest = await store.largest_index(client, entry.org_id, entry.ns_id, bucket)
    batch = list(found)
    stored = await store.stored_indexes(
        client, entry.org_id, entry.ns_id, bucket, [g.id for g in batch]
    )
    interned = groups.intern(batch, bucket=bucket, stored=stored, largest=largest)
    names = {"org": entry.org, "namespace": entry.namespace}
    rows = store.group_rows(entry.org_id, entry.ns_id, bucket, interned, **names)
    await client.insert("access_groups", rows)
    members = store.member_rows(entry.org_id, entry.ns_id, interned, **names)
    if members:
        await client.insert("access_members", members)


def _doc(n: int) -> bytes:
    return n.to_bytes(16, "big")


async def _head(
    client: Any,
    entry: content_directory.Entry,
    doc: int,
    group: bytes,
    *,
    version: int = 1,
    uri: str = "",
    tags: tuple[str, ...] = (),
) -> None:
    row = {
        "org_id": entry.org_id,
        "ns_id": entry.ns_id,
        "doc_key": _doc(doc),
        "content_version": 1,
        "head_version": version,
        "state": "live",
        "org": entry.org,
        "namespace": entry.namespace,
        "writer_bucket": 0,
        "source_uri": uri or f"doc-{doc}",
        "access_group": group,
        "tags": list(tags),
    }
    await client.insert("heads", [row])


async def _served(client: Any, org_id: int, scope: AccessScope, **kw: Any) -> set[int]:
    params: dict[str, Any] = {}
    where = store.access_sql(params, scope, org_id=org_id, groups=CANDIDATES, **kw)
    held = store.withheld_sql(params, scope)
    rows = await client.query_all(
        "SELECT hex(h.doc_key) AS doc FROM heads AS h FINAL "
        f"WHERE {where}{f' AND {held}' if held else ''}",
        params,
    )
    return {int(r["doc"], 16) for r in rows}


async def test_a_narrowing_refuses_the_removed_reader_and_keeps_the_versions_rows(
    shards: Shards,
) -> None:
    org = unique_org("ag-narrow")
    entry, client = await _placed(org, new_mirror_name(), shards.pooled[0])
    both = groups.list_group(
        entry.ns_id, UUID(int=1), AccessList(emails=("ana@example.com", "bob@example.com"))
    )
    narrowed = groups.list_group(entry.ns_id, UUID(int=1), AccessList(emails=("ana@example.com",)))
    await _intern(client, entry, [both])
    await _head(client, entry, 1, both.id)
    version = {"org_id": entry.org_id, "ns_id": entry.ns_id, "doc_key": _doc(1)}
    version |= {"content_version": 1, "chunk": 0, "org": org, "namespace": entry.namespace}
    await client.insert("segments", [{**version, "enc": "sealed"}])
    vector = {k: v for k, v in version.items() if k not in ("org", "namespace")}
    vector |= {"model": "m", "vector": [1, 2], "scale": 1.0, "input_hmac": b"\x01" * 32}
    await client.insert("vectors", [vector])
    bob = await access_scope.reader_principals(org, BOB)
    scope = AccessScope(bob, {entry.ns_id: groups.HeadTerms()})
    assert await _served(client, entry.org_id, scope) == {1}

    # The narrowing: the group of the new list and one head row of the same version.
    await _intern(client, entry, [narrowed])
    await _head(client, entry, 1, narrowed.id, version=2)
    assert await _served(client, entry.org_id, scope) == set()
    ana = AccessScope(await access_scope.reader_principals(org, ANA), scope.terms)
    assert await _served(client, entry.org_id, ana) == {1}
    for table in ("heads FINAL", "segments", "vectors"):
        rows = await client.query_all(
            f"SELECT count() AS n FROM {table} WHERE org_id = {{o:UInt64}}",
            {"o": entry.org_id},
        )
        assert int(rows[0]["n"]) == 1, table


async def test_a_new_group_passes_for_its_readers_as_soon_as_its_rows_land(
    shards: Shards,
) -> None:
    org = unique_org("ag-fresh")
    mirror, ordinary = new_mirror_name(), "docs"
    entry, client = await _placed(org, mirror, shards.pooled[0])
    docs, _ = await _placed(org, ordinary, shards.pooled[0])
    ana = await access_scope.reader_principals(org, ANA)
    terms = {entry.ns_id: groups.HeadTerms(), docs.ns_id: groups.HeadTerms()}
    scope = AccessScope(ana, terms, frozenset({docs.ns_id}))
    for n in range(3):
        group = groups.list_group(
            entry.ns_id, UUID(int=1), AccessList(emails=("ana@example.com", f"{n}@x.org"))
        )
        await _intern(client, entry, [group])
        await _head(client, entry, 10 + n, group.id)
        assert 10 + n in await _served(client, entry.org_id, scope)
    # Group 0 and a connector source's namespace-wide group pass in the ordinary namespace;
    # a mirrored head with no group, beside them on the shard, admits nobody.
    wide = groups.namespace_group(docs.ns_id, UUID(int=2))
    await _intern(client, docs, [groups.namespace_group(docs.ns_id, NIL_SOURCE), wide])
    await _head(client, docs, 1, GROUP_ZERO)
    await _head(client, docs, 2, wide.id)
    await _head(client, entry, 3, GROUP_ZERO)
    assert await _served(client, entry.org_id, scope) == {1, 2, 10, 11, 12}


async def _mirrored_source(org: str, mirror: str, listed: datetime) -> KnowledgeSource:
    source_id = str(uuid4())
    await sources.insert_source(
        KnowledgeSource(
            org=org,
            namespace="docs",
            name="drive",
            kind="gdrive",
            source_id=source_id,
            created_at=listed,
            items=[{"type": "file", "id": "synthetic-file"}],
            access=MIRRORED_ACCESS,
            active=True,
        )
    )
    await mirrors.add_mirror(org, "docs", mirror)
    await mirrors.record_listing(org, mirror, source_id, "drive", listed)
    src = await sources.get_source(org, "docs", "drive")
    assert isinstance(src, KnowledgeSource)
    return src


async def test_stale_permission_evidence_admits_nobody_until_a_listing_completes(
    shards: Shards,
) -> None:
    org = unique_org("ag-stale")
    mirror = new_mirror_name()
    entry, client = await _placed(org, mirror, shards.pooled[0])
    stale = datetime.now(UTC).replace(microsecond=0) - timedelta(
        seconds=settings.knowledge_source_acl_stale_seconds + 60
    )
    src = await _mirrored_source(org, mirror, stale)
    group = groups.list_group(
        entry.ns_id, UUID(src.source_id), AccessList(emails=("ana@example.com",))
    )
    await _intern(client, entry, [group])
    lists = await access_scope.group_lists(client, entry.org_id, entry.ns_id, [group.id])
    assert lists[group.id].access_json == group.access_json

    async def admitted() -> frozenset[bytes]:
        rows = await source_access.registration(src)
        plan = await source_access.probe_plan(src, ANA, rows)
        copies = {_doc(1): groups.MirroredCopy(group.id)}
        return await access_scope.mirror_admitted(plan, mirror, copies, lists, shown=False)

    assert await admitted() == frozenset()
    # A Drive source in a content namespace holds its evidence in its feed: the listing row
    # alone admits nobody, and its feed row, which the listing dates, admits.
    listed = datetime.now(UTC)
    await mirrors.record_listing(org, mirror, src.source_id, "drive", listed)
    assert await admitted() == frozenset()
    key = permission_feeds.FeedKey(org, mirror, src.source_id)
    await permission_feeds.listed(key, started_at=listed, cursor="c0")
    assert await admitted() == {_doc(1)}


async def test_a_switched_sources_copies_stay_withheld_after_its_name_is_reused(
    shards: Shards,
) -> None:
    org = unique_org("ag-switch")
    entry, client = await _placed(org, "docs", shards.pooled[0])
    switched, reused = str(uuid4()), str(uuid4())
    await _intern(client, entry, [groups.namespace_group(entry.ns_id, NIL_SOURCE)])
    await _head(client, entry, 1, GROUP_ZERO, uri=f"{assigned_prefix(switched)}item")
    await _head(client, entry, 2, GROUP_ZERO, uri="https://wiki/page", tags=("source:notes",))
    await _head(client, entry, 3, GROUP_ZERO, uri=f"{assigned_prefix(reused)}item")
    queued = datetime.now(UTC).replace(microsecond=0).isoformat()
    item = Retirement(org, "docs", "notes", switched, "mcp", "docs", ACCESS_CHANGED, queued)
    await source_retirements.write(item, pending=True)
    # The name is registered again, by a new source of its own id.
    await sources.insert_source(
        KnowledgeSource(
            org=org,
            namespace="docs",
            name="notes",
            kind="gdrive",
            source_id=reused,
            created_at=datetime.now(UTC),
            items=[{"type": "folder", "id": "f1"}],
            active=True,
        )
    )
    principals = await access_scope.reader_principals(org, ANA)

    async def served() -> set[int]:
        scope = await access_scope.shard_scope(org, {"docs": entry.ns_id}, principals)
        return await _served(client, entry.org_id, scope)

    assert await served() == {2, 3}
    await source_retirements.write(item, pending=False)  # the retirement ran
    copy_freshness.reset()  # the kept withhold answer runs out
    assert await served() == {1, 2, 3}


async def test_two_orgs_on_one_pooled_shard_never_match_each_others_rows(
    shards: Shards,
) -> None:
    a_org, b_org = unique_org("ag-org-a"), unique_org("ag-org-b")
    mirror = new_mirror_name()
    a, client = await _placed(a_org, mirror, shards.pooled[0])
    b, _ = await _placed(b_org, mirror, shards.pooled[0])
    access = AccessList(emails=("ana@example.com",))
    a_group = groups.list_group(a.ns_id, UUID(int=1), access)
    b_group = groups.list_group(b.ns_id, UUID(int=1), access)
    assert a_group.id != b_group.id and a.ns_id != b.ns_id
    await _intern(client, a, [a_group])
    await _intern(client, b, [b_group])
    await _head(client, a, 1, a_group.id)
    await _head(client, b, 2, b_group.id)
    principals = groups.principals(subject=ANA.subject, emails=ANA.emails)
    for mine, other, doc in ((a, b, 1), (b, a, 2)):
        # Even a scope that names the other org's namespace number reads only its own rows.
        terms = {mine.ns_id: groups.HeadTerms(), other.ns_id: groups.HeadTerms()}
        assert await _served(client, mine.org_id, AccessScope(principals, terms)) == {doc}


async def test_a_reader_in_more_groups_than_the_reader_bound_carries_every_one(
    shards: Shards,
) -> None:
    org = unique_org("ag-many")
    mirror = new_mirror_name()
    entry, client = await _placed(org, mirror, shards.pooled[0])
    source = UUID(int=7)
    count = settings.knowledge_identity_max_groups_per_reader + 1
    now = datetime.now(UTC).replace(microsecond=0)
    keyed = KnowledgeSource(
        org=org, namespace="docs", name="drive", kind="gdrive", source_id=str(source), mirror=mirror
    )
    rows = [
        group_members.membership_row(keyed, f"team-{n}", ["ana@example.com"], now, 1)
        for n in range(count)
    ]
    for start in range(0, count, 200):  # as an identity turn writes them, a page at a time
        await group_members.insert(rows[start : start + 200])
    last = groups.list_group(entry.ns_id, source, AccessList(groups=(f"team-{count - 1}",)))
    await _intern(client, entry, [last])
    await _head(client, entry, 1, last.id)
    principals = await access_scope.reader_principals(org, ANA)
    assert len(principals) > count
    scope = AccessScope(principals, {entry.ns_id: groups.HeadTerms()})
    assert await _served(client, entry.org_id, scope) == {1}

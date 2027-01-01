"""A source's sync state on a Postgres database and content shards of the test's own
(LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-shards.md#sync-state): `put` writes the
cursor head alone and refuses members; a batch's `sync_entries` rows are what `members` and
`entries` read, each key's newest row, an empty member read as gone; a head never written
reads no member; `copy_page` copies the heads Postgres does not hold with their members
onto the shard, keeping one it holds; and `details` and `get_many`, `pg_cursors`' own reads,
read the heads `put` writes."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import content_directory, pg, pg_cursors
from server.knowledge.store import shard_sync, shard_writes
from tests.integration._content_shards import Shards, own_shards
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

CONSUMER = "knowledge_source"


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with own_shards(monkeypatch) as found:
        yield found


async def _placed(shards: Shards, label: str) -> content_directory.Entry:
    return await directory_cases.place(unique_org(label), "docs", shards.pooled[0])


async def _insert(entry: content_directory.Entry, rows: tuple[dict[str, object], ...]) -> None:
    """A batch's `sync_entries` rows, as the writer inserts them on its bucket's shard."""
    ids = {"org_id": entry.org_id, "ns_id": entry.ns_id, "org": entry.org}
    ids["namespace"] = entry.namespace
    client = await content_directory.writer_client(entry.shard_of_bucket(0))
    await shard_writes.insert(client, "sync_entries", [{**ids, **r} for r in rows])


async def _cursor_entries(org: str) -> int:
    return int(await pg.fetchval("SELECT count(*) FROM loom.cursor_entries WHERE org = $1", org))


async def test_put_writes_the_head_alone_and_reads_take_the_newest_entry(
    shards: Shards,
) -> None:
    entry = await _placed(shards, "sync-put")
    org, namespace = entry.org, entry.namespace
    source = str(uuid.uuid4())
    with pytest.raises(ValueError, match="sync entries"):
        await shard_sync.put(
            org, CONSUMER, namespace, "wiki", shard_sync.Row(members={"m": {"e": "x"}})
        )
    await _insert(
        entry,
        shard_sync.entry_rows(
            source, CONSUMER, "wiki", {"items": {"a": "doc://a", "b": "doc://b"}}
        ),
    )
    await shard_sync.put(org, CONSUMER, namespace, "wiki", shard_sync.Row(source, "cursor-1"))
    assert await _cursor_entries(org) == 0
    [head] = await shard_sync.get_many(CONSUMER, [(org, namespace, "wiki", source)])
    assert head.value == "cursor-1"
    assert await shard_sync.members(CONSUMER, org, namespace, "wiki") == [
        ("items", "doc://a"),
        ("items", "doc://b"),
    ]

    # A later batch moves one entry and leaves another: the newest row of each key wins.
    later = {"items": {"a": "doc://a2"}}
    await _insert(entry, shard_sync.entry_rows(source, CONSUMER, "wiki", later, {"items": ["b"]}))
    assert await shard_sync.members(CONSUMER, org, namespace, "wiki") == [("items", "doc://a2")]
    found = await shard_sync.entries(
        CONSUMER,
        [(org, namespace, "wiki", "items", "a"), (org, namespace, "wiki", "items", "b")],
    )
    assert found == [shard_sync.Member(org, namespace, "wiki", "items", "doc://a2")]
    assert await shard_sync.members(CONSUMER, org, namespace, "other") == []
    with pytest.raises(ValueError, match="reads as gone"):
        shard_sync.entry_rows(source, CONSUMER, "wiki", {"items": {"c": ""}})


async def test_copy_page_copies_new_heads_with_their_members(shards: Shards) -> None:
    entry = await _placed(shards, "sync-copy")
    org, namespace = entry.org, entry.namespace
    source = str(uuid.uuid4())
    kept = shard_sync.Row(source, "kept-cursor")
    await shard_sync.put(org, CONSUMER, namespace, "kept", kept)
    heads = [
        ((org, namespace, "kept"), shard_sync.Row(source, "other", members={"m": {"k": "x"}})),
        ((org, namespace, "new"), shard_sync.Row(source, "new-cursor", members={"m": {"n": "y"}})),
    ]
    async with pg.connection() as conn:
        copied = await shard_sync.copy_page(
            conn, CONSUMER, heads, record="sync-copy-test", position="page-1"
        )
        assert await shard_sync.copy_position(conn, "sync-copy-test") == "page-1"
    assert copied == (1, 1)
    assert await _cursor_entries(org) == 0
    found = await shard_sync.get_many(
        CONSUMER, [(org, namespace, "kept", source), (org, namespace, "new", source)]
    )
    assert sorted(h.value for h in found) == ["kept-cursor", "new-cursor"]
    assert await shard_sync.members(CONSUMER, org, namespace, "new") == [("m", "y")]
    assert await shard_sync.members(CONSUMER, org, namespace, "kept") == []


async def test_details_and_get_many_read_the_heads_put_writes(shards: Shards) -> None:
    """`details` and `get_many`, which are `pg_cursors`' reads (a head stays in
    `loom.cursors`), read the heads `put` writes: every head's detail in scope order, none
    of its members on the shard among them, and each head by key, not one written for
    another source id."""
    entry = await _placed(shards, "sync-details")
    org, namespace = entry.org, entry.namespace
    source, other = str(uuid.uuid4()), str(uuid.uuid4())
    members = {"items": {"a": "doc://a"}}
    await _insert(entry, shard_sync.entry_rows(source, CONSUMER, "wiki", members))
    await shard_sync.put(
        org, CONSUMER, namespace, "wiki", shard_sync.Row(source, "c-1", detail='{"pages":1}')
    )
    await shard_sync.put(
        org, CONSUMER, namespace, "drive", shard_sync.Row(other, "c-2", detail='{"pages":2}')
    )
    assert (shard_sync.details, shard_sync.get_many) == (pg_cursors.details, pg_cursors.get_many)
    found = await shard_sync.details(CONSUMER, org, namespace)
    assert found == ['{"pages":2}', '{"pages":1}']
    assert await shard_sync.details(CONSUMER, org, "other") == []
    keys = [(org, namespace, "wiki", source), (org, namespace, "drive", source)]
    heads = await shard_sync.get_many(CONSUMER, keys)
    assert heads == [shard_sync.Head(org, namespace, "wiki", "c-1", '{"pages":1}')]

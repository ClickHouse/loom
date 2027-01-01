"""The permission feed's fault cases (cases.py), run in a child under the cell's own
environment (child.py `feed`) against the run's shard containers. Each case drains a stub
upstream's feed into a mirrored source's copies on a content shard and answers the invariant
it judges and the problems it found, which the runner reports as violations.

feed-gap                      a shared drive joins a Drive source, whose stored cursor holds
                              no token of its corpus, which Drive's feed reads as a gap: the
                              drain records it, the source's mirrored reads admit nobody, a
                              listing that started before the gap leaves it so, and one that
                              started after it admits again
feed-cursor-reset             the stub starts its sequence again and refuses the old cursor:
                              the same, and the listing's cursor, taken before its first
                              page, is the one the next drain reads from
lease-lost-during-revocation  the writer loses its lease while it applies a revocation: the
                              feed row keeps its cursor and drained time, the next drain
                              applies the revocation again, and from then the revoked reader
                              is refused while a reader who keeps access is admitted
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from scripts.gates.testsupport.fault_gate.directory_cases import ShardCases
from server.auth.reader_identity import ReaderIdentity
from server.core import content_directory, content_placement, pg
from server.core.naming import new_mirror_name
from server.knowledge.app import access_scope, source_access
from server.knowledge.app import permission_feeds as feeds
from server.knowledge.domain import access_groups as groups
from server.knowledge.domain.access_groups import MirroredCopy
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import access_groups as store
from server.knowledge.store import mirrors, sources
from server.knowledge.store import permission_feeds as feed_store

ORG = "fg-feed"
ANA = ReaderIdentity("ana", frozenset({"ana@fg.example"}), frozenset({"fg.example"}))
BOB = ReaderIdentity("bob", frozenset({"bob@fg.example"}), frozenset({"fg.example"}))
BOTH = AccessList(emails=("ana@fg.example", "bob@fg.example"))
BOB_ONLY = AccessList(emails=("bob@fg.example",))


@dataclass
class Upstream:
    """The stub upstream's permission feed. A cursor is `<epoch>:<n>`; page `n` holds the
    revocations `changes` names for it, (document, its new list) each, and `head` is the
    page the next change goes to, where a cursor taken now starts. It can start a new
    epoch, which refuses every cursor of the old one."""

    epoch: int = 0
    head: int = 0
    changes: dict[int, list[tuple[int, AccessList]]] = field(default_factory=dict)

    async def start(self) -> str:
        return f"{self.epoch}:{self.head}"

    async def page(self, cursor: str, limit: int) -> feeds.Page:
        epoch, _, n = cursor.partition(":")
        if int(epoch) != self.epoch:
            raise feeds.FeedGap("the upstream started its sequence again")
        found = tuple(self.changes.get(int(n), ()))
        return feeds.Page(found, f"{self.epoch}:{int(n) + 1}", datetime.now(UTC))


@dataclass
class Mirror:
    """A placed mirror namespace, its source and its shard's writer client."""

    entry: content_directory.Entry
    src: KnowledgeSource
    client: Any
    heads: dict[int, int] = field(default_factory=dict)  # document -> head version

    @property
    def key(self) -> feed_store.FeedKey:
        return feed_store.FeedKey(self.entry.org, self.entry.namespace, self.src.source_id)


async def mirror(shard: int, org: str = ORG) -> Mirror:
    """A mirrored Drive source of `org` in a content namespace of its own, so a run on
    stores an earlier run wrote finds its namespace with no other mirror."""
    placed = new_mirror_name()
    async with pg.transaction() as conn:
        made = await content_directory.place(conn, org, [placed], shard=shard)
    await content_placement.insert_placement(made)
    namespace, name = f"docs-{placed[-6:]}", f"drive-{placed[-6:]}"
    await sources.insert_source(
        KnowledgeSource(
            org=org,
            namespace=namespace,
            name=name,
            kind="gdrive",
            source_id=str(uuid4()),
            created_at=datetime.now(UTC),
            items=[{"type": "folder", "id": "fault-gate-folder"}],
            access=MIRRORED_ACCESS,
            active=True,
        )
    )
    await mirrors.add_mirror(org, namespace, placed)
    src = await sources.get_source(org, namespace, name)
    assert isinstance(src, KnowledgeSource), src
    client = await content_directory.writer_client(shard)
    return Mirror(made[0], src, client)


async def listed(m: Mirror, feed: feeds.Feed) -> None:
    """A permissions listing that starts now completes, as a mirror turn completes one: the
    feed's cursor taken before its first page, the listing row, then the feed row."""
    started = datetime.now(UTC)
    cursor = await feed.start()
    org, namespace = m.entry.org, m.entry.namespace
    await mirrors.record_listing(org, namespace, m.src.source_id, m.src.name, started)
    await feed_store.listed(m.key, started_at=started, cursor=cursor)


async def write_head(m: Mirror, doc: int, access: AccessList) -> None:
    """The head row of document `doc` with the group of `access`, as the namespace's writer
    acknowledges it: its access group interned, then the head."""
    entry = m.entry
    group = groups.list_group(entry.ns_id, UUID(m.src.source_id), access)
    largest = await store.largest_index(m.client, entry.org_id, entry.ns_id, 0)
    stored = await store.stored_indexes(m.client, entry.org_id, entry.ns_id, 0, [group.id])
    interned = groups.intern([group], bucket=0, stored=stored, largest=largest)
    names = {"org": entry.org, "namespace": entry.namespace}
    for table, rows in (
        ("access_groups", store.group_rows(entry.org_id, entry.ns_id, 0, interned, **names)),
        ("access_members", store.member_rows(entry.org_id, entry.ns_id, interned, **names)),
    ):
        if rows:
            await m.client.insert(table, rows)
    m.heads[doc] = m.heads.get(doc, 0) + 1
    row = {
        "org_id": entry.org_id,
        "ns_id": entry.ns_id,
        "doc_key": doc.to_bytes(16, "big"),
        "content_version": 1,
        "head_version": m.heads[doc],
        "state": "live",
        "org": entry.org,
        "namespace": entry.namespace,
        "writer_bucket": 0,
        "source_uri": f"fault-gate:{doc}",
        "access_group": group.id,
    }
    await m.client.insert("heads", [row])


async def _applied(m: Mirror, page: feeds.Page) -> bool:
    for doc, access in page.changes:
        await write_head(m, doc, access)
    return True


async def admitted(m: Mirror, reader: ReaderIdentity) -> set[int]:
    """The documents of the mirror whose copy main's check admits `reader` to now, reading
    the source's evidence as a mirrored read does."""
    rows = await m.client.query_all(
        "SELECT hex(doc_key) AS doc, hex(access_group) AS g, access_checked_at AS at "
        "FROM heads FINAL WHERE org_id = {org_id:UInt64} AND ns_id = {ns:UInt64} "
        "AND state = 'live'",
        {"org_id": m.entry.org_id, "ns": m.entry.ns_id},
    )
    copies = {
        int(r["doc"], 16).to_bytes(16, "big"): MirroredCopy(bytes.fromhex(r["g"]), str(r["at"]))
        for r in rows
    }
    lists = await access_scope.group_lists(
        m.client, m.entry.org_id, m.entry.ns_id, [c.group for c in copies.values()]
    )
    plan = await source_access.probe_plan(m.src, reader, await source_access.registration(m.src))
    kept = await access_scope.mirror_admitted(plan, m.entry.namespace, copies, lists, shown=False)
    return {int.from_bytes(doc, "big") for doc in kept}


async def _set_up(shards: Mapping[str, int], upstream: Upstream, problems: list[str]) -> Mirror:
    m = await mirror(shards["pooled-1"])
    await write_head(m, 1, BOTH)
    await listed(m, upstream)
    found = await feeds.drain(m.key, upstream, lambda p, _: _applied(m, p), out_of_time=_never)
    if found.pages != 1 or await admitted(m, ANA) != {1}:
        problems.append("setup: the source held no evidence after its listing and a drain")
    return m


def _never() -> bool:
    return False


async def _gap_closed_by_a_listing(
    m: Mirror, feed: feeds.Feed, problems: list[str], *, what: str
) -> None:
    """The drain of `feed` finds the gap `what`; the source admits nobody until a listing
    that started after it completes."""
    before = datetime.now(UTC)
    found = await feeds.drain(m.key, feed, lambda p, _: _applied(m, p), out_of_time=_never)
    if not found.gap:
        problems.append(f"the drain did not record {what} as a gap")
    for reader in (ANA, BOB):
        if await admitted(m, reader):
            problems.append(f"{reader.subject} was admitted after {what}")
    # A listing that started before the gap does not close it.
    await feed_store.listed(m.key, started_at=before, cursor=await feed.start())
    if await admitted(m, ANA):
        problems.append(f"a listing that started before {what} closed it")
    await listed(m, feed)
    if await admitted(m, ANA) != {1}:
        problems.append(f"a listing that started after {what} did not admit the reader again")


@dataclass
class _DriveItems(feeds.DriveFeed):
    """Drive's feed of a source's corpora, its cursor taken with a token of each, never read
    past a gap: no page of it reaches the store."""

    async def start(self) -> str:
        return json.dumps(dict.fromkeys(self.corpora, "1"), sort_keys=True)


async def feed_gap(shards: Mapping[str, int]) -> list[str]:
    problems: list[str] = []
    m = await mirror(shards["pooled-1"])
    await write_head(m, 1, BOTH)
    await listed(m, _DriveItems("fault-gate", [""]))
    if await admitted(m, ANA) != {1}:
        problems.append("setup: the source held no evidence after its listing")
    # A shared drive item joins the source: the stored cursor holds no token of its corpus.
    grown = _DriveItems("fault-gate", ["", "fault-gate-drive"])
    await _gap_closed_by_a_listing(m, grown, problems, what="a cursor missing a corpus")
    return problems


async def feed_cursor_reset(shards: Mapping[str, int]) -> list[str]:
    problems: list[str] = []
    upstream = Upstream()
    m = await _set_up(shards, upstream, problems)
    upstream.epoch, upstream.head = 1, 0
    await _gap_closed_by_a_listing(m, upstream, problems, what="a cursor reset")
    row = await feed_store.read(m.key)
    if row is None or row.cursor != "1:0":
        problems.append(f"the feed does not resume from the listing's cursor: {row}")
    upstream.changes[0] = [(1, BOB_ONLY)]
    found = await feeds.drain(m.key, upstream, lambda p, _: _applied(m, p), out_of_time=_never)
    if found.pages != 1 or await admitted(m, ANA) or await admitted(m, BOB) != {1}:
        problems.append("the drain after the listing did not apply the new sequence's change")
    return problems


async def lease_lost_during_revocation(shards: Mapping[str, int]) -> list[str]:
    problems: list[str] = []
    upstream = Upstream()
    m = await _set_up(shards, upstream, problems)
    before = await feed_store.read(m.key)
    upstream.changes[1] = [(1, BOB_ONLY)]

    async def lease_lost(page: feeds.Page, may_wait: bool) -> bool:
        return False  # the batch's head insert or its lease re-check did not answer

    found = await feeds.drain(m.key, upstream, lease_lost, out_of_time=_never)
    if not found.held or await feed_store.read(m.key) != before:
        problems.append("the feed moved past a revocation the writer did not acknowledge")
    found = await feeds.drain(m.key, upstream, lambda p, _: _applied(m, p), out_of_time=_never)
    row = await feed_store.read(m.key)
    if found.pages != 1 or row is None or row.cursor != "0:2":
        problems.append(f"the next drain did not apply the revocation again: {row}")
    if await admitted(m, ANA):
        problems.append("the revoked reader was admitted after the revocation was applied")
    if await admitted(m, BOB) != {1}:
        problems.append("the reader who keeps access was refused")
    return problems


CASES: ShardCases = {
    "feed-gap": ("I2", feed_gap),
    "feed-cursor-reset": ("I2", feed_cursor_reset),
    "lease-lost-during-revocation": ("I2", lease_lost_during_revocation),
}

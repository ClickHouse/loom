"""Permission feeds under the Postgres authority, on a Postgres database and content shards
of the test's own (LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/document-sources.md
#permission-feeds), with a stub Drive change list: a permission removed upstream reaches the
copy's head, from the change list's own permissions or a read of the file's, and the reader
loses the copy while a reader who keeps access still reads it; each gap (an expired page
token, a shared drive the account lost, a cursor of other corpora) admits nobody to its
source's copies until a permissions listing that started after it completes, while another
source keeps serving; a gap another process records refuses the next mirrored read here; no
copy reaches a reader its list leaves out, and a lapsed feed admits nobody; a revocation
whose head the writer did not acknowledge leaves the feed row as it was and lands on the
next drain; a page whose own list reads outrun the drain's time writes nothing and moves
nothing, and the next turn's page of half as many changes lands though the cut turn kept no
state; a source in a namespace that is not a content namespace keeps the listing rule; the
feed row's statements; org deletion; and the feed's fault cases."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases, feed_cases
from server.auth.reader_identity import ReaderIdentity
from server.clients import gdrive
from server.core import content_directory, pg
from server.core.naming import new_mirror_name
from server.erasure.store import org_scope
from server.knowledge.app import access_scope, permission_feeds, source_access, source_sync
from server.knowledge.app import content_writer as cw
from server.knowledge.app.source_sync_mirror import drive_access
from server.knowledge.app.writer_client import OutcomeUnknown
from server.knowledge.domain import access_groups as groups
from server.knowledge.domain.access_groups import MirroredCopy
from server.knowledge.domain.content_batch import Entry, Op
from server.knowledge.domain.permission_feeds import DriveReads, FeedRow
from server.knowledge.domain.segments import Segment
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource, mirror_uri
from server.knowledge.store import mirrors, sources
from server.knowledge.store import permission_feeds as feed_store
from server.knowledge.store.permission_feeds import FeedKey
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ANA = ReaderIdentity("ana", frozenset({"ana@example.com"}), frozenset({"example.com"}))
BOB = ReaderIdentity("bob", frozenset({"bob@example.com"}), frozenset({"example.com"}))


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
        access_scope.reset()
        try:
            yield found
        finally:
            access_scope.reset()


@dataclass
class _Drive:
    """A stub Drive change list: the changes after each page token, each file's permissions,
    a fault every read raises, and the token a cursor taken now starts at."""

    pages: dict[str, gdrive.ChangePage] = field(default_factory=dict)
    permissions: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    fault: Exception | None = None
    start: str = "t0"
    reads: list[str] = field(default_factory=list)

    async def changes(self, token: Any, page_token: str, **kw: Any) -> gdrive.ChangePage:
        if self.fault is not None:
            raise self.fault
        return self.pages.get(page_token) or gdrive.ChangePage([], page_token, True)

    async def start_page_token(self, token: Any, **kw: Any) -> str:
        return self.start

    async def file_permissions(self, token: Any, file_id: str, **kw: Any) -> Any:
        self.reads.append(file_id)
        return self.permissions.get(file_id)

    def change(
        self, after: str, file_id: str, then: str, *emails: str, inline: bool = False
    ) -> None:
        """A change of `file_id`'s permissions to `emails`, read from `after` on: given with
        the file (`inline`), as for a My Drive file the account may share, or read apart."""
        file: dict[str, Any] = {"id": file_id, "webViewLink": _link(file_id)}
        if inline:
            file["permissions"] = _permissions(*emails)
        self.pages[after] = gdrive.ChangePage([{"fileId": file_id, "file": file}], then, True)
        self.permissions[file_id] = _permissions(*emails)


@pytest.fixture
def drive(monkeypatch: pytest.MonkeyPatch) -> _Drive:
    stub = _Drive()
    monkeypatch.setattr(gdrive, "changes", stub.changes)
    monkeypatch.setattr(gdrive, "start_page_token", stub.start_page_token)
    monkeypatch.setattr(gdrive, "file_permissions", stub.file_permissions)
    return stub


def _link(file_id: str) -> str:
    return f"https://drive.google.com/file/d/{file_id}/view"


def _permissions(*emails: str) -> list[dict[str, Any]]:
    return [{"type": "user", "role": "reader", "emailAddress": e} for e in emails]


async def _mirror(shards: Shards, label: str) -> content_directory.Entry:
    """A mirror namespace of `docs` in a new org, placed on a pooled shard."""
    org, mirror = unique_org(label), new_mirror_name()
    entry = await directory_cases.place(org, mirror, shards.pooled[0])
    await mirrors.add_mirror(org, "docs", mirror)
    return entry


async def _source(org: str, name: str, mirror: str, namespace: str = "docs") -> KnowledgeSource:
    await sources.insert_source(
        KnowledgeSource(
            org=org,
            namespace=namespace,
            name=name,
            kind="gdrive",
            source_id=str(uuid4()),
            created_at=datetime.now(UTC),
            items=[{"type": "folder", "id": "folder-1"}],
            access=MIRRORED_ACCESS,
            active=True,
        )
    )
    src = await sources.get_source(org, namespace, name)
    assert isinstance(src, KnowledgeSource)
    return replace(src, mirror=mirror)


def _key(src: KnowledgeSource) -> FeedKey:
    return FeedKey(src.org, src.mirror, src.source_id)


async def _listed(src: KnowledgeSource, cursor: str, started: datetime | None = None) -> None:
    """A permissions listing of `src` that started at `started` (now) completes, as the
    mirror turn completes one: the listing row, then the feed row."""
    started = started or datetime.now(UTC)
    await mirrors.record_listing(src.org, src.mirror, src.source_id, src.name, started)
    await feed_store.listed(_key(src), started_at=started, cursor=cursor)


async def _copy(
    entry: content_directory.Entry, src: KnowledgeSource, file_id: str, *emails: str
) -> str:
    """A copy of `file_id` written by the namespace's writer, with the list `emails`."""
    address = mirror_uri(_link(file_id), src.source_id)
    access = drive_access(src, _permissions(*emails))
    group = groups.list_group(entry.ns_id, UUID(src.source_id), access)
    text = f"minutes of {file_id}"
    segment = Segment(chunk=0, chunk_count=1, window_start=0, window_end=len(text), text=text)
    checked = datetime.now(UTC).replace(microsecond=0).isoformat()
    write = Entry(
        source_uri=address,
        op=Op.WRITE,
        segments=(segment,),
        contexts=("",),
        group=group,
        revision=1,
        head={"access_checked_at": checked},
    )
    assert await cw.submit(entry, [write]) == [None]
    return address


async def _heads(entry: content_directory.Entry) -> list[dict[str, Any]]:
    client = await content_directory.writer_client(entry.shard_of_bucket(0))
    return await client.query_all(
        "SELECT source_uri, content_version, head_version, hex(access_group) AS g, "
        "access_checked_at AS at FROM heads FINAL "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND state = 'live' "
        "ORDER BY source_uri",
        {"org_id": entry.org_id, "ns_id": entry.ns_id},
    )


async def _admitted(
    entry: content_directory.Entry, srcs: list[KnowledgeSource], reader: ReaderIdentity
) -> set[str]:
    """The copies of the mirror that a mirrored read admits `reader` to now, under one plan
    of `srcs`, reading their evidence as a search or a fetch does."""
    copies = {
        str(r["source_uri"]).encode(): MirroredCopy(bytes.fromhex(r["g"]), str(r["at"]))
        for r in await _heads(entry)
    }
    client = await content_directory.writer_client(entry.shard_of_bucket(0))
    wanted = sorted({c.group for c in copies.values()})
    lists = await access_scope.group_lists(client, entry.org_id, entry.ns_id, wanted)
    registered = [row for s in srcs for row in await source_access.registration(s)]
    plan = await source_access.probe_plan(srcs[0], reader, registered)
    kept = await access_scope.mirror_admitted(plan, entry.namespace, copies, lists, shown=False)
    return {k.decode() for k in kept}


async def _drain(
    entry: content_directory.Entry, src: KnowledgeSource, feed: permission_feeds.Feed
) -> permission_feeds.Drained:
    reads = DriveReads(source_sync.source_uri_of, drive_access, sources.copies_of_files, 0.0)

    async def apply(page: permission_feeds.Page, may_wait: bool) -> bool:
        return await permission_feeds.apply_drive(
            src, entry, "token", page, reads, set(), may_wait=may_wait, out_of_time=_never
        )

    return await permission_feeds.drain(_key(src), feed, apply, out_of_time=_never)


def _never() -> bool:
    return False


@pytest.mark.parametrize("inline", [True, False])
async def test_a_permission_removed_upstream_reaches_the_head_and_the_reader_loses_the_copy(
    shards: Shards, drive: _Drive, inline: bool
) -> None:
    entry = await _mirror(shards, "pf-revoke")
    src = await _source(entry.org, "drive", entry.namespace)
    feed = permission_feeds.DriveFeed("token", [""])
    await _listed(src, await feed.start())
    address = await _copy(entry, src, "file1", "ana@example.com", "bob@example.com")
    (before,) = await _heads(entry)
    for reader in (ANA, BOB):
        assert await _admitted(entry, [src], reader) == {address}
    drive.change("t0", "file1", "t1", "bob@example.com", inline=inline)

    found = await _drain(entry, src, feed)

    assert (found.pages, found.gap, found.held) == (1, False, False)
    # A list the change list gave is not read again.
    assert drive.reads == ([] if inline else ["file1"])
    assert await _admitted(entry, [src], ANA) == set()
    assert await _admitted(entry, [src], BOB) == {address}
    # One head row for the same content version, with bob's group alone.
    (after,) = await _heads(entry)
    bobs = groups.list_group(
        entry.ns_id, UUID(src.source_id), drive_access(src, _permissions("bob@example.com"))
    )
    assert after["content_version"] == before["content_version"]
    assert after["head_version"] > before["head_version"]
    assert bytes.fromhex(after["g"]) == bobs.id
    assert datetime.fromisoformat(after["at"]) >= datetime.fromisoformat(before["at"])
    row = await feed_store.read(_key(src))
    assert row is not None and json.loads(row.cursor) == {"": "t1"} and row.gap_at is None


@pytest.mark.parametrize(
    "fault", ["an expired page token", "a lost shared drive", "a cursor of other corpora"]
)
async def test_a_gap_admits_nobody_to_its_source_until_a_listing_that_started_after_it(
    shards: Shards, drive: _Drive, fault: str
) -> None:
    entry = await _mirror(shards, "pf-gap")
    hit = await _source(entry.org, "drive-hit", entry.namespace)
    kept = await _source(entry.org, "drive-kept", entry.namespace)
    feed = permission_feeds.DriveFeed("token", [""])
    for src in (hit, kept):
        await _listed(src, await feed.start())
    hit_copy = await _copy(entry, hit, "hit1", "ana@example.com")
    kept_copy = await _copy(entry, kept, "kept1", "ana@example.com")
    assert await _admitted(entry, [hit, kept], ANA) == {hit_copy, kept_copy}
    before_gap = datetime.now(UTC)
    if fault == "an expired page token":
        drive.fault = gdrive.PageTokenRefused("change list: 410")
    elif fault == "a lost shared drive":
        drive.fault = gdrive.NotFound("change list: shared drive not found")
    else:
        # The source reads a shared drive now, whose token the stored cursor lacks.
        feed = permission_feeds.DriveFeed("token", ["", "drive-1"])

    found = await _drain(entry, hit, feed)

    assert found.gap
    assert await _admitted(entry, [hit, kept], ANA) == {kept_copy}
    assert await _admitted(entry, [hit], ANA) == set()
    # A listing that started before the gap leaves it.
    await feed_store.listed(_key(hit), started_at=before_gap, cursor="unused")
    assert await _admitted(entry, [hit, kept], ANA) == {kept_copy}
    # One that started after it admits again, the feed resuming from its cursor.
    drive.fault = None
    cursor = await feed.start()
    await _listed(hit, cursor)
    assert await _admitted(entry, [hit, kept], ANA) == {hit_copy, kept_copy}
    row = await feed_store.read(_key(hit))
    assert row is not None and (row.cursor, row.gap_at) == (cursor, None)


async def test_a_feed_sources_copy_reaches_no_reader_its_list_leaves_out(shards: Shards) -> None:
    """While the feed holds, each reader reads the copy whose list names them and not the
    other's; a source whose feed was drained to before the permission bound admits nobody,
    its list's reader included."""
    entry = await _mirror(shards, "pf-leak")
    held = await _source(entry.org, "drive-held", entry.namespace)
    lapsed = await _source(entry.org, "drive-lapsed", entry.namespace)
    await _listed(held, json.dumps({"": "t0"}))
    bound = timedelta(seconds=settings.knowledge_source_acl_stale_seconds + 60)
    await _listed(lapsed, json.dumps({"": "t0"}), started=datetime.now(UTC) - bound)
    anas = await _copy(entry, held, "ana1", "ana@example.com")
    bobs = await _copy(entry, held, "bob1", "bob@example.com")
    await _copy(entry, lapsed, "ana2", "ana@example.com")
    assert await _admitted(entry, [held, lapsed], ANA) == {anas}
    assert await _admitted(entry, [held, lapsed], BOB) == {bobs}
    assert await _admitted(entry, [lapsed], ANA) == set()


async def test_a_gap_another_process_records_refuses_the_next_mirrored_read_here(
    shards: Shards,
) -> None:
    entry = await _mirror(shards, "pf-process")
    src = await _source(entry.org, "drive", entry.namespace)
    await _listed(src, json.dumps({"": "t0"}))
    address = await _copy(entry, src, "file1", "ana@example.com")
    assert await _admitted(entry, [src], ANA) == {address}
    # Another process's connection: no cache or listen session of this process sits between
    # its write and the next read here.
    await shards.fetch(
        "UPDATE loom.permission_feeds SET gap_at = now() WHERE org = $1 AND namespace = $2",
        entry.org,
        entry.namespace,
    )
    assert await _admitted(entry, [src], ANA) == set()


async def test_a_revocation_the_writer_did_not_acknowledge_lands_on_the_next_drain(
    shards: Shards, drive: _Drive, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _mirror(shards, "pf-lease")
    src = await _source(entry.org, "drive", entry.namespace)
    feed = permission_feeds.DriveFeed("token", [""])
    await _listed(src, await feed.start())
    address = await _copy(entry, src, "file1", "ana@example.com", "bob@example.com")
    before = await feed_store.read(_key(src))
    drive.change("t0", "file1", "t1", "bob@example.com")
    submit, sent = cw.submit, []

    async def lease_lost_once(e: content_directory.Entry, entries: list[Entry]) -> list[Any]:
        sent.append(entries)
        if len(sent) == 1:
            raise OutcomeUnknown()  # the writer lost its lease before the head insert
        return await submit(e, entries)

    monkeypatch.setattr(cw, "submit", lease_lost_once)
    found = await _drain(entry, src, feed)
    assert found.held and found.pages == 0
    assert await feed_store.read(_key(src)) == before
    found = await _drain(entry, src, feed)
    assert found.pages == 1 and len(sent) == 2
    assert await _admitted(entry, [src], ANA) == set()
    assert await _admitted(entry, [src], BOB) == {address}


async def test_a_page_cut_by_the_drains_time_moves_nothing_and_its_smaller_page_lands(
    shards: Shards, drive: _Drive, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _mirror(shards, "pf-cut")
    src = await _source(entry.org, "drive", entry.namespace)
    await _listed(src, json.dumps({"": "t0"}))
    files = [f"cut{n}" for n in range(4)]
    for file_id in files:
        await _copy(entry, src, file_id, "ana@example.com", "bob@example.com")
        drive.permissions[file_id] = _permissions("bob@example.com")
    before_heads, before_row = await _heads(entry), await feed_store.read(_key(src))
    assert before_row is not None
    asked: list[tuple[str, int, int]] = []

    async def changes(
        token: Any, page_token: str, *, limit: int, page_size: int, **kw: Any
    ) -> gdrive.ChangePage:
        # The files from the token on, a request's worth: their changes carry no
        # permissions, so each file's list is read on its own.
        asked.append((page_token, limit, page_size))
        start = int(page_token.removeprefix("t"))
        found = files[start : start + page_size]
        end = start + len(found)
        page = [{"fileId": f, "file": {"id": f, "webViewLink": _link(f)}} for f in found]
        return gdrive.ChangePage(page, f"t{end}", end == len(files))

    monkeypatch.setattr(gdrive, "changes", changes)
    monkeypatch.setattr(settings, "knowledge_source_feed_changes_per_page", 4)
    reads = DriveReads(source_sync.source_uri_of, drive_access, sources.copies_of_files, 0.0)

    def out_of_time() -> bool:
        return len(drive.reads) >= 3  # the drain's time is three files' reads

    turn = permission_feeds.TurnFeed(_key(src), src, reads, datetime.now(UTC))
    await permission_feeds.drain_drive(turn, "token", out_of_time)

    # The page's fourth file finds no time: nothing of the page is written or moved, and
    # the row keeps half the page size.
    assert asked == [("t0", 4, 5)] and drive.reads == files[:3]
    assert await _heads(entry) == before_heads
    assert await feed_store.read(_key(src)) == replace(before_row, page_size=2)
    drive.reads.clear()

    # The turn's listing runs out and its state is not written: the next turn starts with
    # none, and its drain still asks for half as many changes, from the same cursor.
    turn = permission_feeds.TurnFeed(_key(src), src, reads, datetime.now(UTC))
    await permission_feeds.drain_drive(turn, "token", out_of_time)

    # A request passes the share by one, and the three files' head rows land.
    assert asked[1:] == [("t0", 2, 3)] and drive.reads == files[:3]
    bobs = groups.list_group(
        entry.ns_id, UUID(src.source_id), drive_access(src, _permissions("bob@example.com"))
    )
    moved = {str(h["source_uri"]): bytes.fromhex(h["g"]) == bobs.id for h in await _heads(entry)}
    assert moved == {mirror_uri(_link(f), src.source_id): f in files[:3] for f in files}
    row = await feed_store.read(_key(src))
    assert row is not None
    # The page applied doubles the size back to the setting's.
    assert (json.loads(row.cursor), row.drained_to, row.page_size) == (
        {"": "t3"},
        before_row.drained_to,
        0,
    )


async def test_a_source_outside_a_content_namespace_keeps_the_listing_rule(
    shards: Shards,
) -> None:
    org, mirror = unique_org("pf-plain"), new_mirror_name()
    await mirrors.add_mirror(org, "wiki", mirror)
    src = await _source(org, "drive", mirror, namespace="wiki")
    # A feed row with a gap, which the plan never reads for a namespace not placed.
    await feed_store.listed(_key(src), started_at=datetime.now(UTC), cursor="c0")
    await feed_store.record_gap(_key(src), datetime.now(UTC))
    assert await feed_store.evidence(org, [(mirror, src.source_id)]) == {}
    stale = datetime.now(UTC) - timedelta(seconds=settings.knowledge_source_acl_stale_seconds + 60)

    async def plan() -> source_access.ReadPlan:
        return await source_access.probe_plan(src, ANA, await source_access.registration(src))

    await mirrors.record_listing(org, mirror, src.source_id, src.name, stale)
    stale_plan = await plan()
    assert stale_plan.feeds == {} and not stale_plan.listing_current(mirror, src.source_id)
    await mirrors.record_listing(org, mirror, src.source_id, src.name, datetime.now(UTC))
    fresh_plan = await plan()
    assert fresh_plan.feeds == {} and fresh_plan.listing_current(mirror, src.source_id)
    assert (mirror, src.source_id) in fresh_plan.sources


async def _stored(key: FeedKey) -> dict[str, Any]:
    row = await pg.fetchrow(
        "SELECT * FROM loom.permission_feeds WHERE org = $1 AND namespace = $2 AND source_id = $3",
        *key,
    )
    assert row is not None
    found = dict(row)
    assert found.pop("updated_at") is not None
    return found


async def test_the_feed_rows_statements(shards: Shards) -> None:
    entry = await directory_cases.place(unique_org("pf-rows"), "mirror", shards.pooled[0])
    key = FeedKey(entry.org, entry.namespace, str(uuid4()))
    other = FeedKey(entry.org, "elsewhere", key.source_id)
    t = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=6)
    hour = timedelta(hours=1)
    base = {"org": key.org, "namespace": key.namespace, "source_id": key.source_id}

    def stored(
        cursor: str, t0: datetime, drained: datetime, gap: datetime | None, page_size: int = 0
    ) -> dict[str, Any]:
        return {
            **base,
            "cursor": cursor,
            "t0": t0,
            "drained_to": drained,
            "gap_at": gap,
            "page_size": page_size,
        }

    # The first listing gives the feed its cursor, drained to the listing's start.
    await feed_store.listed(key, started_at=t, cursor="a")
    assert await _stored(key) == stored("a", t, t, None)
    # A page moves it on only from the cursor it was read from; the time never goes back.
    assert not await feed_store.advance(key, read_from="x", cursor="b", drained_to=t + hour)
    assert await feed_store.advance(key, read_from="a", cursor="b", drained_to=t + hour)
    assert await feed_store.advance(key, read_from="b", cursor="c", drained_to=None)
    assert await feed_store.advance(key, read_from="c", cursor="d", drained_to=t)
    assert await _stored(key) == stored("d", t, t + hour, None)
    # A later listing with no gap moves t0 alone, never back.
    await feed_store.listed(key, started_at=t + 2 * hour, cursor="L")
    await feed_store.listed(key, started_at=t + hour, cursor="L")
    assert await _stored(key) == stored("d", t + 2 * hour, t + hour, None)
    # The latest gap is kept, and no page moves the feed past one.
    gap = t + 3 * hour
    await feed_store.record_gap(key, gap)
    await feed_store.record_gap(key, gap - hour)
    assert not await feed_store.advance(key, read_from="d", cursor="e", drained_to=gap)
    # A listing that started before the gap leaves it and the cursor; one after closes it,
    # but only with a cursor taken in the turn that started it.
    await feed_store.listed(key, started_at=gap - timedelta(seconds=1), cursor="L1")
    assert await _stored(key) == stored("d", gap - timedelta(seconds=1), t + hour, gap)
    after = gap + timedelta(seconds=1)
    await feed_store.listed(key, started_at=after, cursor="")
    assert await _stored(key) == stored("d", after, t + hour, gap)
    after += timedelta(seconds=1)
    await feed_store.listed(key, started_at=after, cursor="L2")
    assert await _stored(key) == stored("L2", after, after, None)
    # A first listing with no cursor leaves a feed that holds nothing until one gives it.
    bare = FeedKey(key.org, key.namespace, str(uuid4()))
    await feed_store.listed(bare, started_at=t, cursor="")
    assert await feed_store.read(bare) == FeedRow("", t, t, None)
    await feed_store.listed(bare, started_at=t + hour, cursor="B")
    assert await feed_store.read(bare) == FeedRow("B", t + hour, t + hour, None)
    # The drain's page size is the row's until a drain sets another; a listing, a page moved
    # on and a gap leave it.
    await feed_store.set_page_size(bare, 250)
    await feed_store.listed(bare, started_at=t + 2 * hour, cursor="")
    assert await feed_store.advance(bare, read_from="B", cursor="C", drained_to=None)
    await feed_store.record_gap(bare, t + 3 * hour)
    sized = FeedRow("C", t + 2 * hour, t + hour, t + 3 * hour, 250)
    assert await feed_store.read(bare) == sized
    assert await feed_store.evidence(key.org, [(bare.namespace, bare.source_id)]) == {
        (bare.namespace, bare.source_id): sized
    }
    await feed_store.set_page_size(bare, 0)
    assert await feed_store.read(bare) == replace(sized, page_size=0)
    # The evidence read: a content namespace's pair, with or without a row; any other
    # namespace's pair left out.
    await feed_store.listed(other, started_at=t, cursor="o")
    pairs = [
        (key.namespace, key.source_id),
        (key.namespace, "none"),
        (other.namespace, key.source_id),
    ]
    assert await feed_store.evidence(key.org, pairs) == {
        (key.namespace, key.source_id): FeedRow("L2", after, after, None),
        (key.namespace, "none"): None,
    }
    # A restore marks every row of its namespaces, no other.
    restored = t + 5 * hour
    assert await feed_store.mark_restored(key.org, [key.namespace, "absent"], restored) == 2
    assert await _stored(key) == stored("L2", after, after, restored)
    assert (await _stored(other))["gap_at"] is None


async def test_an_org_deletion_leaves_no_feed_row_of_the_org(shards: Shards) -> None:
    gone, kept = unique_org("pf-gone"), unique_org("pf-kept")
    at = datetime.now(UTC)
    for org in (gone, kept):
        for namespace in ("mirror-a", "mirror-b"):
            await feed_store.listed(
                FeedKey(org, namespace, str(uuid4())), started_at=at, cursor="c"
            )
    (batch,) = [b for b in org_scope.PG_ORG_BATCHES if b.table == "loom.permission_feeds"]
    after = None
    while True:
        async with pg.transaction() as conn:
            _, _, after = await org_scope.delete_pg_batch(conn, gone, batch, after, 1)
        if after is None:
            break
    counts = {
        org: await pg.fetchval("SELECT count(*) FROM loom.permission_feeds WHERE org = $1", org)
        for org in (gone, kept)
    }
    assert counts == {gone: 0, kept: 2}


@pytest.mark.parametrize("case", sorted(feed_cases.CASES))
async def test_the_permission_feed_fault_cases(shards: Shards, case: str) -> None:
    _, run = feed_cases.CASES[case]
    assert await run({"pooled-1": shards.pooled[0]}) == []

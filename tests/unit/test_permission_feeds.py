"""Permission evidence from a resumable feed (docs/architecture/document-sources.md
#permission-feeds): the evidence rule over a table of cases and a feed source's recheck age;
the plan reads feed rows only under the Postgres authority and fails closed when it cannot;
a drain's page hands each corpus an even share of `knowledge_source_feed_changes_per_page`
as its bound; the drain moves its row only past pages the writer acknowledged; a page whose
own list reads outrun the drain's time is left unapplied, and when it was the drain's first
the row keeps half the page size, down to one change for each corpus, which a later turn
reads whatever this one wrote, a drain applying pages with none cut doubling it back and a
cut after pages applied keeping it;
Drive's change list as a feed, with inline permissions, the account's own corpus leaving out
a named shared drive's files as the content sync's read does, a per-file list the store
refuses failing closed for its file alone and noted, a per-file read with no answer leaving
the page for the next turn at any age, and a 5xx leaving it while the feed is drained within
half its bound, and past that asked once more after the pace, a second 5xx failing closed
for its file alone and leaving the rest of the page asking once; every mirror turn takes a
cursor before its list reads, a cycle's listing row carries the cursor of the turn that
started it, a wrap and a held-back listing included, and the drain gets half of what is
left; and the table's place in namespace erasure, org deletion and the Postgres census."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, call
from uuid import UUID

import pytest

from server.auth.reader_identity import ReaderIdentity
from server.clients import gdrive
from server.clients._vendor import Redirected, Unreachable
from server.erasure.store import org_scope
from server.erasure.store.steps_pg import PG_NO_MEMORY_CONTENT
from server.knowledge.app import (
    content_sync,
    content_writer,
    source_access,
    source_sync,
    source_sync_content,
    source_sync_mirror,
)
from server.knowledge.app import permission_feeds as app
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.app.writer_client import NamespaceMoved, OutcomeUnknown, WriterStarting
from server.knowledge.domain import access_groups as groups
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.access_list import UNREAD, AccessList
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.domain.kinds import gdrive as drive_kind
from server.knowledge.domain.kinds.gdrive import corpora
from server.knowledge.domain.permission_feeds import DriveReads, FeedRow, declares_feed
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource, home
from server.knowledge.store.permission_feeds import FeedKey
from server.settings import settings

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
MIRROR = "acl-" + "f" * 24
FEED_SID = "11111111-1111-4111-8111-111111111111"
LISTED_SID = "22222222-2222-4222-8222-222222222222"
FEED, LISTED = (MIRROR, FEED_SID), (MIRROR, LISTED_SID)
KEY = FeedKey("acme", MIRROR, FEED_SID)
ANA = ReaderIdentity("ana", frozenset({"ana@example.com"}), frozenset({"example.com"}))
BOUND_S, MAX_AGE_S = 3600, 7 * 86400


@pytest.fixture(autouse=True)
def _bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", BOUND_S)
    monkeypatch.setattr(settings, "knowledge_source_feed_listing_max_age_seconds", MAX_AGE_S)


def _ago(**kw: float) -> datetime:
    return NOW - timedelta(**kw)


def _row(**kw: Any) -> FeedRow:
    fields: dict[str, Any] = {
        "cursor": "c1",
        "t0": _ago(days=6),
        "drained_to": _ago(minutes=30),
        "gap_at": None,
    }
    return FeedRow(**{**fields, **kw})


def test_the_defaults_are_seven_days_of_listing_and_an_hour_of_feed() -> None:
    fields = type(settings).model_fields
    assert fields["knowledge_source_feed_listing_max_age_seconds"].default == 7 * 86400
    assert fields["knowledge_source_acl_stale_seconds"].default == 3600


def test_only_drives_shared_and_connected_sources_keep_evidence_in_a_feed() -> None:
    assert declares_feed("gdrive", "shared") and declares_feed("gdrive", "connected")
    # A crawl lists what a link shares; a push source's webhook carries no cursor.
    for kind, mode in (
        ("gdrive", "crawl"),
        ("gdrive", "worker"),
        ("notion", "shared"),
        ("notion", "connected"),
        ("linear", "shared"),
        ("slack", "shared"),
    ):
        assert not declares_feed(kind, mode), (kind, mode)


CASES: dict[str, tuple[dict[str, Any], tuple[str, str], bool]] = {
    "a listing 30 min old": ({"listing_starts": {LISTED: _ago(minutes=30)}}, LISTED, True),
    "a listing 61 min old": ({"listing_starts": {LISTED: _ago(minutes=61)}}, LISTED, False),
    "a feed listed 6 days ago, drained 30 min ago": ({"feeds": {FEED: _row()}}, FEED, True),
    "a feed drained 61 min ago": (
        {"feeds": {FEED: _row(drained_to=_ago(minutes=61))}},
        FEED,
        False,
    ),
    "a gap after the listing": ({"feeds": {FEED: _row(gap_at=_ago(hours=2))}}, FEED, False),
    "a cursor reset, recorded as a gap": (
        {"feeds": {FEED: _row(gap_at=_ago(seconds=1))}},
        FEED,
        False,
    ),
    "a feed no listing gave a cursor": ({"feeds": {FEED: _row(cursor="")}}, FEED, False),
    "a listing 8 days old": ({"feeds": {FEED: _row(t0=_ago(days=8))}}, FEED, False),
    "a feed source with no row": ({"feeds": {FEED: None}}, FEED, False),
    "only another source in the same mirror has a current feed": (
        {"feeds": {FEED: None, LISTED: _row()}},
        FEED,
        False,
    ),
    # A Notion or Linear push source keeps the listing rule: no listing within the hour.
    "a push source with no listing in the hour": ({}, LISTED, False),
    # A feed source's listing alone, however fresh, is not its evidence.
    "a feed source's fresh listing without its feed": (
        {"feeds": {FEED: _row(drained_to=None)}, "listing_starts": {FEED: _ago(minutes=1)}},
        FEED,
        False,
    ),
}


@pytest.mark.parametrize("case", list(CASES))
def test_the_evidence_rule(case: str) -> None:
    fields, key, admits = CASES[case]
    plan = ReadPlan("acme", reader=ANA, **fields)
    assert plan.listing_current(*key, at=NOW) is admits
    evidence = source_access.AccessEvidence(
        *key, AccessList(emails=("ana@example.com",)), "", (), frozenset()
    )
    assert plan.current_evidence(evidence, at=NOW) is admits


def _admitted(namespace: str, source_id: str) -> source_access.Admitted:
    doc = {
        "namespace": namespace,
        "source_uri": f"https://drive/doc#{source_id}",
        "tags": [f"source-id:{source_id}"],
    }
    return source_access.Admitted(namespace, {}, doc)


@pytest.mark.parametrize(
    ("drained", "past"), [(_ago(seconds=60), False), (_ago(seconds=601), True), (None, True)]
)
def test_a_feed_sources_recheck_age_runs_from_how_far_its_feed_is_drained(
    drained: datetime | None, past: bool
) -> None:
    age = source_access.RecheckAge(600, "gdrive", None)
    plan = ReadPlan("acme", feeds={FEED: _row(drained_to=drained)}, recheck_ages={FEED: age})
    assert plan.past_age(_admitted(*FEED), at=NOW) is past
    # No row, no age it is within.
    plan = ReadPlan("acme", feeds={FEED: None}, recheck_ages={FEED: age})
    assert plan.past_age(_admitted(*FEED), at=NOW)
    # A listed source's age still runs from its listing's start.
    plan = ReadPlan("acme", listing_starts={LISTED: _ago(seconds=60)}, recheck_ages={LISTED: age})
    assert not plan.past_age(_admitted(*LISTED), at=NOW)


# -- the plan's read ------------------------------------------------------------------------


def _registered(kind: str, mode: str) -> dict[str, Any]:
    # A registration row names its kind in `source_kind`; `kind` is the legacy column.
    return {"namespace": "docs", "kind": "", "source_kind": kind, "credential_mode": mode}


async def test_clickhouse_only_reads_no_feed_row(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source_access.pg, "enabled", lambda: False)
    unread = AsyncMock(side_effect=AssertionError("no feed read under ClickHouse alone"))
    monkeypatch.setattr(source_access.feed_store, "evidence", unread)
    assert await source_access._feeds("acme", {FEED: _registered("gdrive", "shared")}) == {}
    unread.assert_not_awaited()


async def test_the_feed_rows_are_read_for_feed_sources_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(source_access.pg, "enabled", lambda: True)
    found = AsyncMock(return_value={FEED: _row()})
    monkeypatch.setattr(source_access.feed_store, "evidence", found)
    rows = {FEED: _registered("gdrive", "connected"), LISTED: _registered("notion", "shared")}
    assert await source_access._feeds("acme", rows) == {FEED: _row()}
    found.assert_awaited_once_with("acme", [FEED])
    found.reset_mock()
    assert await source_access._feeds("acme", {LISTED: _registered("linear", "shared")}) == {}
    found.assert_not_awaited()
    # A mode left empty is `shared`, as the source registry reads it.
    assert await source_access._feeds("acme", {FEED: _registered("gdrive", "")}) == {FEED: _row()}
    found.assert_awaited_once_with("acme", [FEED])


async def test_an_unreadable_feed_row_fails_the_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source_access.pg, "enabled", lambda: True)
    broken = AsyncMock(side_effect=ConnectionError("postgres is away"))
    monkeypatch.setattr(source_access.feed_store, "evidence", broken)
    # It raises into `prepare`, which binds an unread plan that admits nobody, as after a
    # listing read that failed.
    with pytest.raises(ConnectionError):
        await source_access._feeds("acme", {FEED: _registered("gdrive", "shared")})


# -- the drain ------------------------------------------------------------------------------


@dataclass
class _Store:
    """`store`'s statements on one row, as Postgres runs them."""

    row: FeedRow | None
    gaps: list[datetime] = field(default_factory=list)

    async def read(self, key: FeedKey) -> FeedRow | None:
        return self.row

    async def advance(
        self, key: FeedKey, *, read_from: str, cursor: str, drained_to: datetime | None
    ) -> bool:
        row = self.row
        if row is None or row.cursor != read_from or row.gap_at is not None:
            return False
        kept = row.drained_to if drained_to is None else max(drained_to, row.drained_to or NOW)
        self.row = replace(row, cursor=cursor, drained_to=kept)
        return True

    async def record_gap(self, key: FeedKey, at: datetime) -> None:
        self.gaps.append(at)
        if self.row is not None:
            self.row = replace(self.row, gap_at=at)

    async def set_page_size(self, key: FeedKey, page_size: int) -> None:
        if self.row is not None:
            self.row = replace(self.row, page_size=page_size)


@dataclass
class _Feed:
    pages: dict[str, app.Page | Exception]
    read: list[str] = field(default_factory=list)
    sizes: list[int] = field(default_factory=list)

    async def start(self) -> str:
        return "start"

    async def page(self, cursor: str, limit: int) -> app.Page:
        self.read.append(cursor)
        self.sizes.append(limit)
        found = self.pages[cursor]
        if isinstance(found, Exception):
            raise found
        return found


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> _Store:
    s = _Store(_row(cursor="c1", drained_to=_ago(minutes=50)))
    for name in ("read", "advance", "record_gap", "set_page_size"):
        monkeypatch.setattr(app.store, name, getattr(s, name))
    return s


def _time(turns: int) -> Callable[[], bool]:
    left = [turns]

    def out() -> bool:
        left[0] -= 1
        return left[0] < 0

    return out


async def test_an_unacknowledged_page_leaves_the_row_and_is_read_again(stored: _Store) -> None:
    before = stored.row
    feed = _Feed({"c1": app.Page(("revoke",), "c2", NOW)})
    applied: list[tuple[Any, ...]] = []

    async def lost_lease(page: app.Page, may_wait: bool) -> bool:
        applied.append(page.changes)
        return False  # the batch ended outcome_unknown

    found = await app.drain(KEY, feed, lost_lease, out_of_time=_time(5))
    assert (found.held, found.pages) == (True, 0)
    assert stored.row == before

    async def acknowledged(page: app.Page, may_wait: bool) -> bool:
        applied.append(page.changes)
        return True

    found = await app.drain(KEY, feed, acknowledged, out_of_time=_time(5))
    assert (found.held, found.pages) == (False, 1)
    assert feed.read == ["c1", "c1"] and applied == [("revoke",), ("revoke",)]
    assert stored.row is not None and (stored.row.cursor, stored.row.drained_to) == ("c2", NOW)


async def test_the_drained_time_never_passes_an_unacknowledged_change(stored: _Store) -> None:
    assert stored.row is not None
    drained = stored.row.drained_to
    # A page cut at its bound says nothing of the changes after it: the time stays.
    feed = _Feed({"c1": app.Page(("a",), "c2", None), "c2": app.Page(("b",), "c3", NOW)})

    async def first_only(page: app.Page, may_wait: bool) -> bool:
        return page.changes == ("a",)

    found = await app.drain(KEY, feed, first_only, out_of_time=_time(5))
    assert (found.pages, found.held) == (1, True)
    assert (stored.row.cursor, stored.row.drained_to) == ("c2", drained)


async def test_a_gap_is_recorded_and_the_next_drain_waits_for_a_listing(stored: _Store) -> None:
    feed = _Feed({"c1": app.FeedGap("token refused")})
    found = await app.drain(KEY, feed, AsyncMock(return_value=True), out_of_time=_time(5))
    assert found.gap and len(stored.gaps) == 1
    again = await app.drain(KEY, feed, AsyncMock(return_value=True), out_of_time=_time(5))
    assert again.unlisted and feed.read == ["c1"]


@pytest.mark.parametrize("row", [None, _row(cursor=""), _row(gap_at=NOW)])
async def test_a_feed_with_no_cursor_or_a_gap_is_not_read(
    stored: _Store, row: FeedRow | None
) -> None:
    stored.row = row
    feed = _Feed({})
    assert (await app.drain(KEY, feed, AsyncMock(), out_of_time=_time(5))).unlisted
    assert feed.read == []


async def test_a_row_a_listing_moved_meanwhile_stops_the_drain(stored: _Store) -> None:
    feed = _Feed({"c1": app.Page(("a",), "c2", None), "c2": app.Page(("b",), "c3", NOW)})

    async def listing_resets(page: app.Page, may_wait: bool) -> bool:
        assert stored.row is not None
        stored.row = replace(stored.row, cursor="from-listing")
        return True

    found = await app.drain(KEY, feed, listing_resets, out_of_time=_time(5))
    assert found.pages == 0 and feed.read == ["c1"]
    assert stored.row is not None and stored.row.cursor == "from-listing"


async def test_the_drain_stops_when_the_turn_runs_out(stored: _Store) -> None:
    feed = _Feed({"c1": app.Page(("a",), "c2", None), "c2": app.Page(("b",), "c3", None)})
    found = await app.drain(KEY, feed, AsyncMock(return_value=True), out_of_time=_time(1))
    assert found.pages == 1 and feed.read == ["c1"]


def _drained_ago(stored: _Store, minutes: float) -> None:
    """The row drained `minutes` before the real clock, which the drain reads."""
    assert stored.row is not None
    stored.row = replace(stored.row, drained_to=datetime.now(UTC) - timedelta(minutes=minutes))


@pytest.mark.parametrize(("minutes", "waits"), [(10, True), (29, True), (31, False), (50, False)])
async def test_a_page_may_wait_for_a_read_only_within_half_the_bound(
    stored: _Store, minutes: float, waits: bool
) -> None:
    _drained_ago(stored, minutes)
    told: list[bool] = []

    async def apply(page: app.Page, may_wait: bool) -> bool:
        told.append(may_wait)
        return True

    await app.drain(KEY, _Feed({"c1": app.Page(("a",), "c2", NOW)}), apply, out_of_time=_time(5))
    assert told == [waits]


# -- Drive's change list --------------------------------------------------------------------


def _drive(*items: dict[str, str], mode: str = "shared") -> KnowledgeSource:
    return KnowledgeSource(
        org="acme",
        namespace="docs",
        name="drive",
        kind="gdrive",
        source_id=FEED_SID,
        items=list(items),
        credential_mode=mode,
        access=MIRRORED_ACCESS,
        mirror=MIRROR,
    )


def test_a_drive_source_reads_each_shared_drive_and_its_own_corpus() -> None:
    folder, drive = {"type": "folder", "id": "f1"}, {"type": "shared_drive", "id": "d1"}
    assert corpora(_drive(folder, drive).items) == ["", "d1"]
    assert corpora(_drive(drive).items) == ["d1"]


async def test_drives_cursor_holds_a_token_of_each_corpus(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {
        ("", "t1"): gdrive.ChangePage([{"fileId": "a"}], "t2", True),
        ("d1", "u1"): gdrive.ChangePage([{"fileId": "b"}], "u2", False),
    }

    async def changes(
        token: Any, page_token: str, *, drive_id: str, fields: str, limit: int, page_size: int
    ) -> Any:
        assert limit == 5  # the page's bound, shared by the corpora
        assert page_size == 6  # one request passes the share
        # Each changed file comes with its permissions where Drive gives them.
        assert fields == gdrive.CHANGE_FIELDS_WITH_PERMISSIONS
        assert fields.endswith(gdrive.LISTED_WITH_PERMISSIONS.removeprefix(gdrive.LISTED))
        return pages[(drive_id, page_token)]

    async def start(token: Any, *, drive_id: str) -> str:
        return {"": "t1", "d1": "u1"}[drive_id]

    monkeypatch.setattr(gdrive, "changes", changes)
    monkeypatch.setattr(gdrive, "start_page_token", start)
    feed = app.DriveFeed("tok", ["", "d1"])
    cursor = await feed.start()
    assert json.loads(cursor) == {"": "t1", "d1": "u1"}
    page = await feed.page(cursor, 10)
    assert json.loads(page.cursor) == {"": "t2", "d1": "u2"}
    assert len(page.changes) == 2
    # One corpus cut at its bound: the feed is not drained to the read's time.
    assert page.drained_to is None
    pages[("d1", "u1")] = gdrive.ChangePage([], "u2", True)
    assert (await feed.page(cursor, 10)).drained_to is not None


async def test_the_own_corpus_leaves_out_a_named_shared_drives_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own: list[dict[str, Any]] = [
        {"fileId": "a", "file": {"id": "a", "driveId": "d1"}},  # d1's corpus reports it
        {"fileId": "b", "file": {"id": "b", "driveId": "d9"}},  # a drive no item names
        {"fileId": "c", "file": {"id": "c"}},
        {"fileId": "d", "removed": True},
    ]
    pages = {
        "": gdrive.ChangePage(own, "t2", True),
        "d1": gdrive.ChangePage(
            [{"fileId": "a", "file": {"id": "a", "driveId": "d1"}}], "u2", True
        ),
    }

    async def changes(token: Any, page_token: str, *, drive_id: str, **kw: Any) -> Any:
        return pages[drive_id]

    monkeypatch.setattr(gdrive, "changes", changes)
    page = await app.DriveFeed("tok", ["", "d1"]).page(json.dumps({"": "t1", "d1": "u1"}), 10)
    assert [c["fileId"] for c in page.changes] == ["b", "c", "d", "a"]


async def test_both_change_readers_leave_out_a_named_shared_drives_files_alike(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own: list[dict[str, Any]] = [
        {"fileId": "a", "file": {"id": "a", "driveId": "d1"}},
        {"fileId": "b", "file": {"id": "b", "driveId": "d9"}},
        {"fileId": "c", "file": {"id": "c"}},
        {"fileId": "d", "removed": True},
    ]
    assert [drive_kind.in_named_drive("", c, {"d1"}) for c in own] == [True, False, False, False]
    # A shared drive's own corpus reports its files.
    assert not drive_kind.in_named_drive("d1", own[0], {"d1"})

    async def changes(token: Any, page_token: str, *, drive_id: str, **kw: Any) -> Any:
        return gdrive.ChangePage([] if drive_id else own, "t2", True)

    monkeypatch.setattr(gdrive, "changes", changes)
    src = _drive({"type": "folder", "id": "f1"}, {"type": "shared_drive", "id": "d1"})
    tokens = {"": "t1", "d1": "u1"}
    page = await app.DriveFeed("tok", corpora(src.items)).page(json.dumps(tokens), 10)
    noted: list[str] = []

    def note(feed: Any, change: dict[str, Any], listing: Any) -> None:
        noted.append(change["fileId"])

    monkeypatch.setattr(source_sync_content._Feed, "note", note)
    listing = source_sync_content.gdrive_items.Listing()
    await source_sync_content._read(
        "tok", src, source_sync_content._Feed(tokens), listing, skip=set()
    )
    assert [c["fileId"] for c in page.changes] == noted == ["b", "c", "d"]


async def test_a_lost_shared_drive_takes_no_token_and_the_next_drain_finds_a_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def start(token: Any, *, drive_id: str) -> str:
        if drive_id == "d1":
            raise gdrive.NotFound("shared drive gone")
        return "t1"

    monkeypatch.setattr(gdrive, "start_page_token", start)
    feed = app.DriveFeed("tok", ["", "d1"])
    cursor = await feed.start()
    assert json.loads(cursor) == {"": "t1"}
    with pytest.raises(app.FeedGap):
        await feed.page(cursor, 10)
    # The account's own corpus is never lost: its 404 is a failure the turn notes.
    monkeypatch.setattr(gdrive, "start_page_token", AsyncMock(side_effect=gdrive.NotFound("")))
    with pytest.raises(gdrive.NotFound):
        await app.DriveFeed("tok", [""]).start()


@pytest.mark.parametrize(
    "fault",
    [gdrive.PageTokenRefused("change list: 410"), gdrive.NotFound("shared drive gone")],
)
async def test_a_refused_token_or_a_lost_shared_drive_is_a_gap(
    monkeypatch: pytest.MonkeyPatch, fault: Exception
) -> None:
    monkeypatch.setattr(gdrive, "changes", AsyncMock(side_effect=fault))
    feed = app.DriveFeed("tok", [""])
    with pytest.raises(app.FeedGap):
        await feed.page(json.dumps({"": "t1"}), 10)


@pytest.mark.parametrize("cursor", ["", "not json", '{"": "t1"}', '{"": "t1", "d1": ""}'])
async def test_a_cursor_of_other_corpora_is_a_gap(cursor: str) -> None:
    feed = app.DriveFeed("tok", ["", "d1"])
    with pytest.raises(app.FeedGap):
        await feed.page(cursor, 10)


def test_a_page_keeps_each_files_newest_change() -> None:
    a, b = "a" * 20, "b" * 20
    changes = [
        {"fileId": a, "file": {"id": a, "name": "old"}},
        {"fileId": a, "file": {"id": a, "name": "new"}},
        {"fileId": b, "removed": True},
        {"changeType": "drive", "driveId": "d1"},
        {"fileId": "../x", "file": {}},
        "not a change",
    ]
    found = app._changed_files(changes)
    assert set(found) == {a, b}
    assert found[a].file == {"id": a, "name": "new"} and found[b].file is None
    trashed = app._changed_files([{"fileId": a, "file": {"id": a, "trashed": True}}])
    assert trashed[a].file is None


# -- applying a page ------------------------------------------------------------------------

ADDRESS = "https://drive.example/file/one"
BOBS = AccessList(emails=("bob@example.com",))


async def _no_copies(*args: Any) -> list[dict[str, Any]]:
    return []


READS = DriveReads(lambda f: str(f.get("webViewLink") or ""), lambda src, p: BOBS, _no_copies, 0.0)


async def test_a_files_copy_is_found_by_its_link_or_by_its_file_id() -> None:
    listed, removed = "a" * 20, "b" * 20
    copies = AsyncMock(return_value=[{"source_uri": "https://kept#x", "file_id": removed}])
    reads = replace(READS, copies_of=copies)
    files = app._changed_files(
        [
            {"fileId": listed, "file": {"id": listed, "webViewLink": "https://d/a"}},
            {"fileId": removed, "removed": True},
        ]
    )
    src = _drive()
    found = await app._addresses(src, files, reads)
    assert found == {f"https://d/a#{FEED_SID}": listed, "https://kept#x": removed}
    # The stored copies are read from the source's mirror, for the removed file alone.
    copies.assert_awaited_once_with("acme", MIRROR, home(src)[1], [removed])


@dataclass
class _Writer:
    entry: Any
    heads: dict[bytes, cb.StoredHead]
    submitted: list[list[cb.Entry]] = field(default_factory=list)
    outcome: Exception | list[Any] | None = None


def _head(group: bytes) -> cb.StoredHead:
    row = {"access_group": group, "source_uri": ADDRESS}
    return cb.StoredHead(doc_address(ADDRESS), 3, 9, "live", 1, "", (), (), row)


@pytest.fixture
def writer(monkeypatch: pytest.MonkeyPatch) -> _Writer:
    entry = type("E", (), {"ns_id": 8})()
    w = _Writer(entry, {})

    async def addresses(src: Any, files: Any, reads: Any) -> dict[str, str]:
        return {ADDRESS: next(iter(files))}

    async def live_heads(entry: Any, addresses: Any) -> dict[bytes, cb.StoredHead]:
        return w.heads

    async def submit(entry: Any, entries: list[cb.Entry]) -> list[Any]:
        w.submitted.append(entries)
        if isinstance(w.outcome, Exception):
            raise w.outcome
        return w.outcome or [None] * len(entries)

    monkeypatch.setattr(app, "_addresses", addresses)
    monkeypatch.setattr(app, "_live_heads", live_heads)
    monkeypatch.setattr(gdrive, "file_permissions", AsyncMock(return_value=[]))
    monkeypatch.setattr(content_writer, "submit", submit)
    return w


PAGE = app.Page(({"fileId": "f" * 20, "file": {"id": "f" * 20}},), "c2", NOW)


async def _apply(writer: _Writer) -> bool:
    return await app.apply_drive(
        _drive(), writer.entry, "tok", PAGE, READS, set(), may_wait=True, out_of_time=_never
    )


def _never() -> bool:
    return False


async def test_a_changed_list_is_a_head_row_for_the_same_content_version(writer: _Writer) -> None:
    writer.heads = {doc_address(ADDRESS): _head(b"old-group")}
    assert await _apply(writer)
    ((entry,),) = writer.submitted
    group = groups.list_group(8, UUID(FEED_SID), BOBS)
    assert (entry.op, entry.content_version, entry.over) == (cb.Op.METADATA, 3, cb.Read(3, 9))
    assert entry.group == group and "access_checked_at" in entry.head


async def test_an_unchanged_list_or_a_copy_with_no_head_writes_nothing(writer: _Writer) -> None:
    writer.heads = {doc_address(ADDRESS): _head(groups.list_group(8, UUID(FEED_SID), BOBS).id)}
    assert await _apply(writer)
    writer.heads = {}
    assert await _apply(writer)
    assert writer.submitted == []


@pytest.mark.parametrize(
    "outcome",
    [OutcomeUnknown(), WriterStarting(1.0), NamespaceMoved("moved"), ["refused: stale head"]],
)
async def test_a_page_the_writer_did_not_acknowledge_answers_false(
    writer: _Writer, outcome: Exception | list[Any]
) -> None:
    writer.heads = {doc_address(ADDRESS): _head(b"old-group")}
    writer.outcome = outcome
    assert not await _apply(writer)


def _change(**file: Any) -> app._Change:
    return app._Change("f" * 20, {"id": "f" * 20, **file})


def _one() -> app._PageReads:
    """The reads of a page of one file, with time left."""
    return app._PageReads(_never)


async def test_a_files_list_comes_from_the_change_list_where_drive_gives_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = AsyncMock(side_effect=AssertionError("no read of a list the change list gave"))
    monkeypatch.setattr(gdrive, "file_permissions", read)
    seen: list[Any] = []

    def access_of(src: Any, permissions: Any) -> AccessList:
        seen.append(permissions)
        return BOBS

    reads = replace(READS, access_of=access_of)
    inline = [{"type": "user", "role": "reader", "emailAddress": "bob@example.com"}]
    listless: set[str] = set()
    change = _change(permissions=inline)
    found = await app._list_of(_drive(), "tok", change, reads, listless, _one(), may_wait=True)
    assert found == BOBS and seen == [inline] and listless == set()


@pytest.mark.parametrize(
    ("answer", "read"),
    [
        ([{"type": "anyone", "role": "reader"}], [{"type": "anyone", "role": "reader"}]),
        (None, None),  # a 404 or a 403: the store will not say
        (gdrive.VendorError("files.permissions: 400", status=400), None),
        (Redirected("files.permissions: 302", status=302, location="https://x.example/"), None),
        (gdrive.VendorError("files.permissions: the body is not JSON"), None),
    ],
)
async def test_a_list_the_store_refuses_fails_closed_for_that_file_alone(
    monkeypatch: pytest.MonkeyPatch, answer: Any, read: Any
) -> None:
    monkeypatch.setattr(gdrive, "file_permissions", AsyncMock(side_effect=[answer]))
    seen: list[Any] = []

    def access_of(src: Any, permissions: Any) -> AccessList:
        seen.append(permissions)
        return BOBS

    listless: set[str] = set()
    reads = replace(READS, access_of=access_of)
    # A page that may wait still does not wait for an answer a later try would not change.
    await app._list_of(_drive(), "tok", _change(), reads, listless, _one(), may_wait=True)
    assert seen == [read]
    # The file the store gave no list for is named, for the turn's note.
    assert listless == (set() if read else {"f" * 20})


RATE_LIMITED = gdrive.RateLimited("slow down", status=429)
REFUSED = gdrive.CredentialRefused("401", status=401)
NO_ANSWER = Unreachable("files.permissions: ConnectError")
UNAVAILABLE = gdrive.VendorError("files.permissions: 503", status=503)


def _applies(
    writer: _Writer, listless: set[str], out_of_time: Callable[[], bool] = _never
) -> app.Apply:
    reads = replace(READS, access_of=source_sync_mirror.drive_access)

    async def apply(page: app.Page, may_wait: bool) -> bool:
        return await app.apply_drive(
            _drive(),
            writer.entry,
            "tok",
            page,
            reads,
            listless,
            may_wait=may_wait,
            out_of_time=out_of_time,
        )

    return apply


def _files_page(monkeypatch: pytest.MonkeyPatch, count: int) -> app.Page:
    """A page of `count` changed files whose changes carry no permissions, each with a copy
    whose live head has another list's group."""
    ids = [str(n) * 20 for n in range(count)]
    addresses = {f"{ADDRESS}/{n}": i for n, i in enumerate(ids)}

    async def every_address(src: Any, files: Any, reads: Any) -> dict[str, str]:
        return addresses

    async def every_head(entry: Any, found: Any) -> dict[bytes, cb.StoredHead]:
        return {doc_address(a): _head(b"old-group") for a in found}

    monkeypatch.setattr(app, "_addresses", every_address)
    monkeypatch.setattr(app, "_live_heads", every_head)
    return app.Page(tuple({"fileId": i, "file": {"id": i}} for i in ids), "c2", NOW)


@pytest.mark.parametrize(
    ("fault", "minutes"),
    [
        (RATE_LIMITED, 10),
        (RATE_LIMITED, 50),
        (REFUSED, 10),
        (REFUSED, 50),
        (NO_ANSWER, 10),
        (NO_ANSWER, 50),  # no answer is the store's state, not the file's
        (UNAVAILABLE, 10),
    ],
)
async def test_a_rate_limit_a_refused_credential_or_a_failed_read_stops_the_page(
    monkeypatch: pytest.MonkeyPatch,
    stored: _Store,
    writer: _Writer,
    fault: Exception,
    minutes: float,
) -> None:
    read = AsyncMock(side_effect=fault)
    monkeypatch.setattr(gdrive, "file_permissions", read)
    writer.heads = {doc_address(ADDRESS): _head(b"old-group")}
    _drained_ago(stored, minutes)
    before = stored.row

    # The page is not applied and the row stays where it was: the next turn reads it again.
    with pytest.raises(type(fault)):
        await app.drain(KEY, _Feed({"c1": PAGE}), _applies(writer, set()), out_of_time=_time(5))
    assert stored.row == before and writer.submitted == [] and read.await_count == 1


async def test_no_answer_ends_a_page_at_its_first_read_past_half_the_bound(
    monkeypatch: pytest.MonkeyPatch, stored: _Store, writer: _Writer
) -> None:
    page = _files_page(monkeypatch, 10)
    read = AsyncMock(side_effect=NO_ANSWER)
    monkeypatch.setattr(gdrive, "file_permissions", read)
    _drained_ago(stored, 50)
    before = stored.row

    # A stalled endpoint costs the page one read's timeout, not one per file.
    with pytest.raises(Unreachable):
        await app.drain(KEY, _Feed({"c1": page}), _applies(writer, set()), out_of_time=_time(5))
    assert read.await_count == 1 and stored.row == before and writer.submitted == []


async def test_a_pages_own_list_reads_stop_at_the_drains_time_and_nothing_of_it_is_applied(
    monkeypatch: pytest.MonkeyPatch, stored: _Store, writer: _Writer
) -> None:
    page = _files_page(monkeypatch, 3)
    read = AsyncMock(return_value=[])
    monkeypatch.setattr(gdrive, "file_permissions", read)
    advance = AsyncMock(side_effect=AssertionError("a cut page moves no row"))
    monkeypatch.setattr(app.store, "advance", advance)
    monkeypatch.setattr(settings, "knowledge_source_feed_changes_per_page", 1000)
    before = stored.row
    assert before is not None

    # The drain's time runs out once the page's first file is read.
    def out_of_time() -> bool:
        return read.await_count > 0

    apply = _applies(writer, set(), out_of_time)
    found = await app.drain(KEY, _Feed({"c1": page}), apply, out_of_time=out_of_time)

    # No head row of the page is written and the row's cursor and times stay: a smaller
    # page from the same cursor holds the files read so far.
    assert found == app.Drained(cut=True, page_size=500)
    assert read.await_count == 1 and writer.submitted == []
    assert stored.row == replace(before, page_size=500)
    advance.assert_not_awaited()


async def test_past_half_the_bound_a_second_5xx_fails_closed_and_the_page_goes_on(
    monkeypatch: pytest.MonkeyPatch, stored: _Store, writer: _Writer
) -> None:
    read = AsyncMock(side_effect=[UNAVAILABLE, UNAVAILABLE])
    monkeypatch.setattr(gdrive, "file_permissions", read)
    writer.heads = {doc_address(ADDRESS): _head(b"old-group")}
    _drained_ago(stored, 40)
    listless: set[str] = set()

    found = await app.drain(
        KEY, _Feed({"c1": PAGE}), _applies(writer, listless), out_of_time=_time(5)
    )

    # The copy admits nobody, the file is counted for the turn's note, and the row moves on.
    ((entry,),) = writer.submitted
    assert entry.group == groups.list_group(8, UUID(FEED_SID), UNREAD)
    assert listless == {"f" * 20} and found.pages == 1 and read.await_count == 2
    assert stored.row is not None and stored.row.cursor == "c2"


async def test_past_half_the_bound_a_5xx_is_asked_once_more_after_the_pace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    anyone = [{"type": "anyone", "role": "reader"}]
    read = AsyncMock(side_effect=[UNAVAILABLE, anyone])
    events: list[str] = []

    async def file_permissions(token: Any, file_id: str) -> Any:
        events.append("read")
        return await read(token, file_id)

    async def sleep(s: float) -> None:
        events.append(f"sleep {s}")

    monkeypatch.setattr(gdrive, "file_permissions", file_permissions)
    monkeypatch.setattr(app.asyncio, "sleep", sleep)
    seen: list[Any] = []

    def access_of(src: Any, permissions: Any) -> AccessList:
        seen.append(permissions)
        return BOBS

    reads = replace(READS, access_of=access_of, pace_s=0.25)
    listless: set[str] = set()
    found = await app._list_of(_drive(), "tok", _change(), reads, listless, _one(), may_wait=False)
    # The second answer is the file's list: one blip does not darken it for a cycle.
    assert found == BOBS and seen == [anyone] and listless == set()
    # The pace comes between the two asks, and once more after the file as for any read.
    assert events == ["read", "sleep 0.25", "read", "sleep 0.25"]


async def test_past_half_the_bound_a_page_asks_a_5xx_twice_only_until_one_fails_twice(
    monkeypatch: pytest.MonkeyPatch, writer: _Writer
) -> None:
    page = _files_page(monkeypatch, 10)
    read = AsyncMock(side_effect=UNAVAILABLE)
    monkeypatch.setattr(gdrive, "file_permissions", read)
    listless: set[str] = set()

    assert await _applies(writer, listless)(page, False)

    # The first file is asked twice in vain, and the rest of the page asks once each.
    assert read.await_count == 11
    assert listless == {c["fileId"] for c in page.changes}
    (entries,) = writer.submitted
    unread = groups.list_group(8, UUID(FEED_SID), UNREAD)
    assert len(entries) == 10 and all(e.group == unread for e in entries)


async def test_a_removed_file_reads_unread_with_no_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gdrive, "file_permissions", AsyncMock(side_effect=AssertionError))
    listless: set[str] = set()
    removed = app._Change("f" * 20, None)
    found = await app._list_of(_drive(), "tok", removed, READS, listless, _one(), may_wait=True)
    assert found.unread
    assert listless == set()


async def test_the_files_the_store_gave_no_list_for_are_noted_on_the_turn(
    monkeypatch: pytest.MonkeyPatch, writer: _Writer
) -> None:
    writer.heads = {doc_address(ADDRESS): _head(b"old-group")}
    monkeypatch.setattr(gdrive, "file_permissions", AsyncMock(return_value=None))
    read_for_write = AsyncMock(return_value=writer.entry)
    monkeypatch.setattr(app.content_directory, "read_for_write", read_for_write)

    async def drain(
        key: FeedKey, feed: Any, apply: app.Apply, *, out_of_time: Any, least: int
    ) -> Any:
        assert await apply(PAGE, True)
        return app.Drained(pages=1)

    monkeypatch.setattr(app, "drain", drain)
    reads = replace(READS, access_of=source_sync_mirror.drive_access)
    turn = app.TurnFeed(KEY, _drive(), reads, NOW)
    await app.drain_drive(turn, "tok", lambda: False)
    # The copy admits nobody, and the turn's note counts the files with no list.
    ((entry,),) = writer.submitted
    assert entry.group == groups.list_group(8, UUID(FEED_SID), UNREAD)
    assert turn.notes == ["permission feed: changed files the store gave no list for: 1"]


@pytest.mark.parametrize(("per_page", "drives", "each"), [(11, 1, 5), (60, 1, 30), (10, 10, 1)])
async def test_a_drains_page_hands_each_corpus_an_even_share_of_the_setting_as_its_bound(
    monkeypatch: pytest.MonkeyPatch, stored: _Store, per_page: int, drives: int, each: int
) -> None:
    """A page of a turn's drain hands each corpus the source reads an even share of
    `knowledge_source_feed_changes_per_page` as the bound of its read (`limit` of
    `gdrive.changes`), and never less than 1. The odd size fails a share rounded up, whose
    bounds add up to more than the setting; the even size fails a share below the exact
    half; the source with more corpora than the setting fails a share of 0. Each request
    asks for one more than the share, so one request passes it."""
    ids = sorted(f"d{n}" for n in range(1, drives + 1))
    asked: list[tuple[str, int, int]] = []

    async def changes(
        token: Any, page_token: str, *, drive_id: str, fields: str, limit: int, page_size: int
    ) -> Any:
        asked.append((drive_id, limit, page_size))
        return gdrive.ChangePage([], page_token, True)

    monkeypatch.setattr(gdrive, "changes", changes)
    monkeypatch.setattr(app.content_directory, "read_for_write", AsyncMock())
    monkeypatch.setattr(settings, "knowledge_source_feed_changes_per_page", per_page)
    stored.row = _row(cursor=json.dumps({"": "t1", **dict.fromkeys(ids, "u1")}))
    shared = [{"type": "shared_drive", "id": drive} for drive in ids]
    turn = app.TurnFeed(KEY, _drive({"type": "folder", "id": "f1"}, *shared), READS, NOW)
    await app.drain_drive(turn, "tok", lambda: False)
    assert asked == [(corpus, each, each + 1) for corpus in ("", *ids)] and turn.notes == []


async def _cut(page: app.Page, may_wait: bool) -> bool:
    raise app.PageCut


async def test_a_drains_first_page_cut_halves_the_rows_page_size_until_pages_apply(
    monkeypatch: pytest.MonkeyPatch, stored: _Store
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_feed_changes_per_page", 1000)
    feed = _Feed({"c1": app.Page(("a",), "c2", NOW)})
    found = await app.drain(KEY, feed, _cut, out_of_time=_time(5))
    # The cut page moves nothing, and the row keeps half its size for the next drain.
    assert found == app.Drained(cut=True, page_size=500)
    assert stored.row is not None and (stored.row.cursor, stored.row.page_size) == ("c1", 500)

    found = await app.drain(KEY, feed, AsyncMock(return_value=True), out_of_time=_time(5))
    # The next drain asks for it, and its page applied doubles it back to the setting's.
    assert feed.sizes == [1000, 500] and (found.pages, found.page_size) == (1, 0)
    assert (stored.row.cursor, stored.row.page_size) == ("c2", 0)


@pytest.mark.parametrize(("kept", "next_size"), [(250, 500), (500, 0), (600, 0)])
async def test_pages_applied_with_none_cut_double_the_page_size_toward_the_setting(
    monkeypatch: pytest.MonkeyPatch, stored: _Store, kept: int, next_size: int
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_feed_changes_per_page", 1000)
    assert stored.row is not None
    stored.row = replace(stored.row, page_size=kept)
    feed = _Feed({"c1": app.Page(("a",), "c2", None), "c2": app.Page(("b",), "c3", NOW)})
    found = await app.drain(KEY, feed, AsyncMock(return_value=True), out_of_time=_time(5))
    assert feed.sizes == [kept, kept] and found.pages == 2
    # Doubled, and 0 once it reaches the setting's.
    assert found.page_size == stored.row.page_size == next_size


async def test_a_cut_after_pages_applied_keeps_the_page_size(
    monkeypatch: pytest.MonkeyPatch, stored: _Store
) -> None:
    """A drain with a backlog runs out of time partway through a page that came after
    others: the size fit a page, the drain's time ran out, and halving it would shrink the
    page every turn."""
    monkeypatch.setattr(settings, "knowledge_source_feed_changes_per_page", 1000)
    assert stored.row is not None
    stored.row = replace(stored.row, page_size=250)
    resize = AsyncMock(side_effect=AssertionError("the size is unchanged"))
    monkeypatch.setattr(app.store, "set_page_size", resize)
    feed = _Feed({"c1": app.Page(("a",), "c2", None), "c2": app.Page(("b",), "c3", None)})

    async def second_cut(page: app.Page, may_wait: bool) -> bool:
        if page.changes == ("b",):
            raise app.PageCut
        return True

    found = await app.drain(KEY, feed, second_cut, out_of_time=_time(5))
    assert found == app.Drained(pages=1, cut=True, page_size=250)
    assert feed.sizes == [250, 250] and stored.row.cursor == "c2"
    resize.assert_not_awaited()


async def test_a_page_of_one_change_cut_stays_at_one(
    monkeypatch: pytest.MonkeyPatch, stored: _Store
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_feed_changes_per_page", 1000)
    assert stored.row is not None
    stored.row = replace(stored.row, page_size=1)
    found = await app.drain(
        KEY, _Feed({"c1": app.Page(("a",), "c2", NOW)}), _cut, out_of_time=_time(5)
    )
    assert found.page_size == stored.row.page_size == 1


def _cut_drive(monkeypatch: pytest.MonkeyPatch, drives: int) -> tuple[Any, list[tuple[int, int]]]:
    """A turn of a source reading its own corpus and `drives` shared drives, whose drain's
    first page is cut, and the (limit, page_size) each change-list request asks for."""
    monkeypatch.setattr(app.content_directory, "read_for_write", AsyncMock())
    monkeypatch.setattr(app, "apply_drive", AsyncMock(side_effect=app.PageCut))
    asked: list[tuple[int, int]] = []

    async def changes(token: Any, page_token: str, *, limit: int, page_size: int, **kw: Any) -> Any:
        asked.append((limit, page_size))
        return gdrive.ChangePage([{"fileId": "a"}], page_token, True)

    monkeypatch.setattr(gdrive, "changes", changes)
    shared = [{"type": "shared_drive", "id": f"d{n}"} for n in range(drives)]
    return app.TurnFeed(KEY, _drive({"type": "folder", "id": "f1"}, *shared), READS, NOW), asked


@pytest.mark.parametrize(
    ("kept", "each", "next_size"),
    [
        (120, 2, 60),
        (60, 1, 50),
        # One change for each corpus: a smaller size would ask each corpus for one still.
        (50, 1, 50),
        # Cut while the source read fewer corpora.
        (7, 1, 50),
    ],
)
async def test_a_cut_halves_the_page_size_down_to_one_change_for_each_corpus(
    monkeypatch: pytest.MonkeyPatch, stored: _Store, kept: int, each: int, next_size: int
) -> None:
    """A page gives each corpus an even share of its size, at least 1 (`DriveFeed.page`), so
    below one change for each corpus a smaller size asks for the same page: a cut halves the
    size down to the source's 50 corpora, and a smaller size the row holds is read as 50."""
    monkeypatch.setattr(settings, "knowledge_source_feed_changes_per_page", 1000)
    turn, asked = _cut_drive(monkeypatch, 49)
    cursor = json.dumps({"": "t1", **{f"d{n}": "u1" for n in range(49)}})
    stored.row = _row(cursor=cursor, page_size=kept)
    await app.drain_drive(turn, "tok", lambda: False)
    assert asked == [(each, each + 1)] * 50
    assert stored.row is not None and stored.row.page_size == next_size
    note = (
        "permission feed: a page's list reads did not fit the drain's time; "
        f"the next page asks for {next_size} changes"
    )
    assert turn.notes == [note]


async def test_a_source_with_more_corpora_than_the_setting_keeps_the_settings_page_size(
    monkeypatch: pytest.MonkeyPatch, stored: _Store
) -> None:
    """With more corpora than `knowledge_source_feed_changes_per_page`, every page asks each
    corpus for one change already: a cut leaves the row at the setting's, and the note names
    the setting's size."""
    monkeypatch.setattr(settings, "knowledge_source_feed_changes_per_page", 10)
    turn, asked = _cut_drive(monkeypatch, 10)
    resize = AsyncMock(side_effect=AssertionError("the size is unchanged"))
    monkeypatch.setattr(app.store, "set_page_size", resize)
    stored.row = _row(cursor=json.dumps({"": "t1", **{f"d{n}": "u1" for n in range(10)}}))
    await app.drain_drive(turn, "tok", lambda: False)
    assert asked == [(1, 2)] * 11
    assert turn.notes == [
        "permission feed: a page's list reads did not fit the drain's time; "
        "the next page asks for 10 changes"
    ]
    resize.assert_not_awaited()


@pytest.mark.parametrize(
    ("found", "noted"),
    [
        (app.Drained(cut=True, page_size=500), True),
        # Pages applied before the cut: the drain's time ran out, and the size stays.
        (app.Drained(pages=2, cut=True, page_size=500), False),
    ],
)
async def test_a_drains_first_page_cut_is_noted_with_the_next_size(
    monkeypatch: pytest.MonkeyPatch, found: app.Drained, noted: bool
) -> None:
    monkeypatch.setattr(app.content_directory, "read_for_write", AsyncMock())
    monkeypatch.setattr(app, "drain", AsyncMock(return_value=found))
    turn = app.TurnFeed(KEY, _drive(), READS, NOW)
    await app.drain_drive(turn, "tok", lambda: False)
    note = (
        "permission feed: a page's list reads did not fit the drain's time; "
        "the next page asks for 500 changes"
    )
    assert turn.notes == ([note] if noted else [])


async def test_a_turn_that_ends_after_a_cut_leaves_the_next_turn_the_smaller_page(
    monkeypatch: pytest.MonkeyPatch, stored: _Store
) -> None:
    """The row keeps the size as the drain ends, before the listing's first page: a turn
    whose listing then runs out of pass time writes no state, and the next turn still asks
    for half as many changes."""
    monkeypatch.setattr(settings, "knowledge_source_feed_changes_per_page", 1000)
    monkeypatch.setattr(app.content_directory, "read_for_write", AsyncMock())
    asked: list[tuple[int, int]] = []

    async def changes(token: Any, page_token: str, *, limit: int, page_size: int, **kw: Any) -> Any:
        asked.append((limit, page_size))
        return gdrive.ChangePage([{"fileId": "a"}], "t2", True)

    monkeypatch.setattr(gdrive, "changes", changes)
    monkeypatch.setattr(gdrive, "start_page_token", AsyncMock(return_value="t9"))
    monkeypatch.setattr(app, "apply_drive", AsyncMock(side_effect=app.PageCut))
    stored.row = _row(cursor=json.dumps({"": "t1"}))
    src = _drive({"type": "folder", "id": "f1"})
    await app.TurnFeed(KEY, src, READS, NOW).before_listing("tok", {}, lambda: False)
    # The listing runs out here, and the turn keeps no state.
    await app.TurnFeed(KEY, src, READS, NOW).before_listing("tok", {}, lambda: False)
    assert asked == [(1000, 1000), (500, 501)]


# -- the mirror turn ------------------------------------------------------------------------


def _run(gate: Any = None, *, left_s: float = 100.0) -> Any:
    stop_after = time.monotonic() + left_s
    budget = type("Budget", (), {"exhausted": lambda self: False, "stop_after": stop_after})()
    return type("Run", (), {"budget": budget, "content_gate": gate})()


@dataclass
class _Started:
    """A feed whose cursors are taken in turn, and the order the turn reached it in."""

    cursors: list[str | Exception]
    order: list[str] = field(default_factory=list)

    async def start(self) -> str:
        self.order.append("cursor")
        found = self.cursors.pop(0)
        if isinstance(found, Exception):
            raise found
        return found


def _drained(feed: _Started, budgets: list[Any] | None = None) -> Any:
    async def drain_drive(turn: Any, token: Any, out_of_time: Any) -> _Started:
        feed.order.append("drain")
        if budgets is not None:
            budgets.append(out_of_time)
        return feed

    return drain_drive


async def test_every_turn_drains_then_takes_a_cursor_before_its_first_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    feed, budgets = _Started(["C1", "C2"]), list[Any]()
    monkeypatch.setattr(app, "drain_drive", _drained(feed, budgets))

    async def list_items(*args: Any, **kw: Any) -> str:
        feed.order.append("list")
        return "listing"

    monkeypatch.setattr(source_sync_mirror.gdrive_items, "list_items", list_items)
    turn = app.TurnFeed(KEY, _drive(), READS, NOW)
    listing = await source_sync_mirror._feed_lister(_drive(), turn, {}, _run(), "tok")
    assert listing == "listing" and feed.order == ["drain", "cursor", "list"]
    assert turn.taken == "C1"
    # The drain stops at half of what is left of the pass: the listing keeps the rest.
    (drain_budget,) = budgets
    assert 45 < drain_budget.__self__.stop_after - time.monotonic() <= 50
    # A turn that goes on with a cycle takes a cursor of its own too, and reads the cycle's.
    kept = app.TurnFeed(KEY, _drive(), READS, NOW)
    detail = {app.CURSOR_KEY: {"since": _ago(days=1).isoformat(), "cursor": "C0"}}
    await source_sync_mirror._feed_lister(_drive(), kept, detail, _run(), "tok")
    assert (kept.taken, kept.cycle) == ("C2", (_ago(days=1).isoformat(), "C0"))


async def test_a_cursor_not_taken_is_noted_and_the_listing_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app, "drain_drive", _drained(_Started([gdrive.RateLimited("slow")])))
    turn = app.TurnFeed(KEY, _drive(), READS, NOW)
    await turn.before_listing("tok", {}, lambda: False)
    assert turn.taken == "" and turn.notes == ["permission feed: no cursor taken (RateLimited)"]


@dataclass
class _Lists:
    """What a mirror turn's own reads answer around its feed: where its list reads stopped
    (None: it read every list), and the publication owed when its listing row would land
    ('' for none)."""

    stopped_at: str | None = None
    owed: str = ""


@pytest.fixture
def lists(monkeypatch: pytest.MonkeyPatch) -> _Lists:
    found = _Lists()

    async def refresh_lists(*args: Any) -> tuple[bool, str | None]:
        return True, found.stopped_at  # every changed list written

    async def publications_owed(*args: Any) -> str:
        return found.owed

    monkeypatch.setattr(source_sync_mirror, "_refresh_lists", refresh_lists)
    monkeypatch.setattr(source_sync_mirror.documents, "publications_owed", publications_owed)
    monkeypatch.setattr(source_sync_mirror.store, "every_copy", AsyncMock(return_value=[]))
    monkeypatch.setattr(source_sync_mirror.sync, "require_current", AsyncMock())
    monkeypatch.setattr(source_sync_mirror.mirror_store, "record_listing", AsyncMock())
    return found


async def _turn(lists: _Lists, state: dict[str, Any], at: datetime, stopped_at: str | None) -> None:
    """One mirror turn at `at` whose list reads stopped at `stopped_at` (None: every list
    read): its feed drained and a cursor taken (`_feed_lister`), then its lists, listing row
    and state as `source_sync_mirror._in_mirror` writes them."""
    result = source_sync.TurnResult()
    feed = app.TurnFeed(KEY, _drive(), READS, at)
    await feed.before_listing("tok", state, lambda: False)
    lists.stopped_at = stopped_at
    opened = ("tok", source_sync_mirror.gdrive_items.Listing(), [])
    await source_sync_mirror._in_mirror(_drive(), opened, state, at, _run(), result, feed=feed)
    state.update(result.kind_state)


async def test_a_cycles_listing_row_carries_the_cursor_of_the_turn_that_started_it(
    monkeypatch: pytest.MonkeyPatch, lists: _Lists
) -> None:
    listed = AsyncMock()
    monkeypatch.setattr(app.store, "listed", listed)
    monkeypatch.setattr(app, "drain_drive", _drained(_Started(["C1", "C2", "C3", "C4"])))
    t1, t2, t3, t4 = (NOW + timedelta(hours=h) for h in range(1, 5))
    state: dict[str, Any] = {}
    await _turn(lists, state, t1, "m")  # a cycle begins
    assert state[app.CURSOR_KEY] == {"since": t1.isoformat(), "cursor": "C1"}
    # Past the wrap the turn completes the cycle and begins the next, whose lists after the
    # wrap it read: that cycle's cursor is this turn's, taken before those reads.
    await _turn(lists, state, t2, "d")
    await _turn(lists, state, t3, "b")
    # A turn that reads every list vouches for its own start; no cycle runs after it.
    await _turn(lists, state, t4, None)
    assert listed.await_args_list == [
        call(KEY, started_at=t1, cursor="C1"),
        call(KEY, started_at=t2, cursor="C2"),
        call(KEY, started_at=t4, cursor="C4"),
    ]
    assert state[app.CURSOR_KEY] == {}


async def test_a_cycle_no_turn_took_a_cursor_for_resumes_no_feed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed = AsyncMock()
    monkeypatch.setattr(app.store, "listed", listed)
    # A cycle that began before its mirror was a content namespace: no cursor under its start.
    turn = app.TurnFeed(KEY, _drive(), READS, NOW, taken="C9")
    turn.cycle = (_ago(hours=1).isoformat(), "C8")
    await turn.listed(_ago(hours=2))
    listed.assert_awaited_once_with(KEY, started_at=_ago(hours=2), cursor="")


async def test_a_listing_held_back_after_a_wrap_keeps_the_old_cycle_and_its_cursor(
    monkeypatch: pytest.MonkeyPatch, lists: _Lists
) -> None:
    listed = AsyncMock()
    monkeypatch.setattr(app.store, "listed", listed)
    monkeypatch.setattr(app, "drain_drive", _drained(_Started(["C1", "C2", "C3"])))
    t1, t2, t3 = (NOW + timedelta(hours=h) for h in range(1, 4))
    state: dict[str, Any] = {}
    await _turn(lists, state, t1, "m")
    # Past the wrap a publication is owed: `write_listing` writes the old cycle back, and
    # the turn's state keeps that cycle's cursor with it, not this turn's.
    lists.owed = "owed"
    await _turn(lists, state, t2, "d")
    listed.assert_not_awaited()
    assert state["lists_since"] == t1.isoformat()
    assert state[app.CURSOR_KEY] == {"since": t1.isoformat(), "cursor": "C1"}
    # The next wrap lands the old cycle's row, with the cursor of the turn that started it.
    lists.owed = ""
    await _turn(lists, state, t3, "b")
    listed.assert_awaited_once_with(KEY, started_at=t1, cursor="C1")


def test_a_turn_that_moves_no_cycle_moves_no_cursor() -> None:
    turn = app.TurnFeed(KEY, _drive(), READS, NOW, taken="C2")
    turn.cycle = (_ago(hours=1).isoformat(), "C1")
    # A turn whose lists were not all written leaves the cycle and its cursor as they were.
    untouched: dict[str, Any] = {}
    turn.keep(untouched)
    assert untouched == {}


async def test_a_turn_asks_for_a_feed_only_under_postgres_for_a_feed_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    placed = AsyncMock(return_value={("acme", MIRROR)})
    monkeypatch.setattr(app.content_directory, "placed", placed)
    feed_of, run = source_sync_mirror._feed_of, _run(content_sync)
    monkeypatch.setattr(source_sync_mirror.pg, "enabled", lambda: False)
    assert await feed_of(_drive(), MIRROR, NOW, run) is None
    monkeypatch.setattr(source_sync_mirror.pg, "enabled", lambda: True)
    assert await feed_of(_drive(mode="crawl"), MIRROR, NOW, run) is None
    assert await feed_of(_drive(), "", NOW, run) is None
    # A pass with no content gate asks for none.
    assert await feed_of(_drive(), MIRROR, NOW, _run()) is None
    placed.assert_not_awaited()
    found = await feed_of(_drive(mode="connected"), MIRROR, NOW, run)
    assert isinstance(found, app.TurnFeed) and (found.key, found.started) == (KEY, NOW)
    # The feed reads through the mirror turn's own helpers, at its pace.
    assert found.reads.access_of is source_sync_mirror.drive_access
    assert found.reads.pace_s == source_sync_mirror.PERMISSIONS_PACE_S
    # A mirror that is not a content namespace lists alone.
    placed.return_value = set()
    assert await feed_of(_drive(), MIRROR, NOW, run) is None


async def test_a_failed_drain_is_noted_and_the_listing_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken = AsyncMock(side_effect=ConnectionError("postgres is away"))
    monkeypatch.setattr(app.content_directory, "read_for_write", broken)
    turn = app.TurnFeed(KEY, _drive(), READS, NOW)
    feed = await app.drain_drive(turn, "tok", lambda: False)
    assert isinstance(feed, app.DriveFeed) and feed.corpora == []
    assert turn.notes == ["permission feed: not drained (ConnectionError)"]


# -- org deletion and the census ------------------------------------------------------------


def test_the_table_holds_no_memory_content_and_org_deletion_deletes_it() -> None:
    assert len(PG_NO_MEMORY_CONTENT["loom.permission_feeds"]) >= 20
    (batch,) = [b for b in org_scope.PG_ORG_BATCHES if b.table == "loom.permission_feeds"]
    assert [k for k, _ in batch.keys] == ["namespace", "source_id"]
    # A batch is appended, never inserted: a running deletion's cursor names its position.
    assert org_scope.PG_ORG_BATCHES[-1] is batch

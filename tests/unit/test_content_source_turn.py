"""The turn of a Drive folder source in a content namespace
(server/knowledge/app/source_sync_content.py,
docs/architecture/content-shards.md#change-feeds) over the in-memory world of
test_knowledge_source_sync.py: a first turn's reconciliation lists whole and takes the
change list's token; later turns read the change list from it, write what changed, and
retire what it reports removed once a lookup confirms it, reading only those copies; a
folder moved in is listed whole and one moved out starts a reconciliation, or, while one
runs, lets it go on and another follow; a refused token starts a reconciliation; one too
long for a turn goes on from where its listing is whole, reading the change list on each
turn and retiring each span's absent copies, even past a cut walk; a full request starts it
again; a lost shared drive holds back none of the other items, and each item is checked
once, a few at a time, within the pass. Also the change list's reads (`gdrive.changes`) and
a capped listing (`source_gdrive_items.list_items`)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.clients import gdrive
from server.knowledge.app import mirror_readiness, source_gdrive_items, source_sync
from server.knowledge.app import source_sync_content as content
from server.knowledge.domain import source_passes as passes
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.settings import settings
from tests.unit.test_content_sync import _Gate
from tests.unit.test_knowledge_source_sync import (
    DOCS,
    FOLDER,
    NS,
    ORG,
    OTHER,
    _detail,
    _file,
    _listings,
    _source,
    _World,
)
from tests.unit.test_knowledge_source_sync import world as world  # the fixture

T1, T2, T3, T4, T5 = (f"2026-01-0{d}T00:00:00.000Z" for d in (1, 2, 3, 4, 5))
DRIVE = "0AbCdEfGhIjKlMn"


class _Feed:
    """The change list: its start token, and the changes each page token reads, ending at
    the new start token; a token in `refused` answers 410, and a shared drive in `lost`
    404."""

    def __init__(self, world: _World) -> None:
        self.start = "s1"
        self.pages: dict[str, tuple[list[dict[str, Any]], str]] = {}
        self.refused: set[str] = set()
        self.lost: set[str] = set()
        self.read: list[str] = []
        self.id_reads: list[list[str]] = []
        world.file_answers["startPageToken"] = self.start_token
        world.file_answers["changes"] = self.answer

    def start_token(self, request: httpx.Request) -> httpx.Response:
        drive = request.url.params.get("driveId", "")
        if drive in self.lost:
            return httpx.Response(404, json={"error": {"status": "x"}})
        return httpx.Response(200, json={"startPageToken": self.start + drive})

    def answer(self, request: httpx.Request) -> httpx.Response:
        token = request.url.params["pageToken"]
        self.read.append(token)
        if request.url.params.get("driveId", "") in self.lost:
            return httpx.Response(404, json={"error": {"status": "x"}})
        if token in self.refused:
            return httpx.Response(410, json={"error": {"status": "x"}})
        changes, start = self.pages.get(token, ([], token))
        return httpx.Response(200, json={"changes": changes, "newStartPageToken": start})


def _changed(f: dict[str, Any], **kw: Any) -> dict[str, Any]:
    return {"changeType": "file", "fileId": f["id"], "file": {"parents": [FOLDER], **f, **kw}}


def _removed(file_id: str) -> dict[str, Any]:
    return {"changeType": "file", "fileId": file_id, "removed": True}


def _stored(world: _World, file_id: str, revision: str) -> str:
    """A copy of `file_id` the sync stored at `revision`."""
    uri = source_sync.source_uri_of(_file(file_id, DOCS, revision))
    world.docs[uri] = {
        "actor": SYNC_WORKER_ACTOR,
        "tags": ["source-kind:design_doc", "source:decks"],
        "metadata": {"ingested_from": file_id, "source_revision": revision},
        "content": "# Design",
    }
    return uri


def _uri(file_id: str) -> str:
    return source_sync.source_uri_of(_file(file_id, DOCS, T1))


@pytest.fixture
def feed(world: _World, monkeypatch: pytest.MonkeyPatch) -> _Feed:
    reads: list[list[str]] = []

    async def copies_of_files(org: str, ns: str, tag: str, ids: Any) -> list[dict[str, str]]:
        reads.append(sorted(ids))
        copies = await world.source_revisions(org, ns, tag, searchable_only=True)
        return [c for c in copies if c["file_id"] in set(ids)]

    monkeypatch.setattr(source_sync.store, "copies_of_files", copies_of_files)
    found = _Feed(world)
    found.id_reads = reads
    return found


def _turn(world: _World) -> source_sync.PassResult:
    """One pass with the source's namespace a content namespace."""
    return asyncio.run(source_sync.run_sync(content_gate=_Gate(placed={(ORG, NS)})))


def test_a_first_turn_lists_whole_and_takes_the_change_lists_token(
    world: _World, feed: _Feed
) -> None:
    world.files = [_file("doc1", DOCS, T1), _file("doc2", DOCS, T2)]
    result = _turn(world)
    assert (result.synced, result.changed) == (1, 2)
    assert "modifiedTime >" not in _listings(world)[0]
    detail = _detail(world)
    assert detail[content.FEED] == {"": "s1"}
    assert detail.get(content.RECONCILE) is None and detail["full_listed_at"]
    assert detail[content.FOLDERS] == [FOLDER]
    assert feed.read == []


def test_a_later_turn_reads_the_change_list_from_its_token_and_lists_nothing(
    world: _World, feed: _Feed
) -> None:
    world.files = [_file("doc1", DOCS, T1)]
    _turn(world)
    world.requests.clear()
    world.upserts.clear()
    feed.pages["s1"] = ([_changed(_file("doc3", DOCS, T3))], "s2")
    result = _turn(world)
    assert (result.synced, result.changed) == (1, 1)
    assert [inp.source_uri for inp, _ in world.upserts] == [_uri("doc3")]
    assert _listings(world) == [] and feed.read == ["s1"]
    assert _detail(world)[content.FEED] == {"": "s2"}
    # The next turn reads on from the new token, which brought nothing.
    world.upserts.clear()
    _turn(world)
    assert world.upserts == [] and feed.read == ["s1", "s2"]


def test_a_file_reported_removed_is_retired_once_a_lookup_confirms_it_gone(
    world: _World, feed: _Feed, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [_file(f"doc{n}", DOCS, T1) for n in (1, 2, 3, 4)]
    _turn(world)
    assert set(world.docs) == {_uri(f"doc{n}") for n in (1, 2, 3, 4)}
    feed.pages["s1"] = (
        [
            # Deleted: the lookup answers 404.
            _removed("doc1"),
            # In the trash.
            _changed(_file("doc2", DOCS, T2), trashed=True),
            # Moved to a folder no item reaches.
            _changed(_file("doc3", DOCS, T2), parents=[OTHER]),
            # Reported removed, yet the lookup finds it in the folder: kept.
            _removed("doc4"),
        ],
        "s2",
    )
    world.file_answers["doc2"] = httpx.Response(
        200, json={**_file("doc2", DOCS, T2), "trashed": True}
    )
    world.file_answers["doc3"] = httpx.Response(
        200, json={**_file("doc3", DOCS, T2), "parents": [OTHER]}
    )
    world.file_answers["doc4"] = httpx.Response(
        200, json={**_file("doc4", DOCS, T1), "parents": [FOLDER]}
    )
    every = _counted_every_copy(monkeypatch)
    result = _turn(world)
    assert result.failed == 0
    assert set(world.docs) == {_uri("doc4")}
    assert _detail(world)[content.FEED] == {"": "s2"}
    # Only the copies of the files the list named were read: by the address it gave, and
    # by id for those it gave no file for.
    assert every == [] and feed.id_reads == [["doc1", "doc4"]]


def _counted_every_copy(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Each read of every copy of the source, from now on."""
    reads: list[int] = []
    real = source_sync.store.every_copy

    async def counted(*a: Any, **kw: Any) -> Any:
        reads.append(1)
        return await real(*a, **kw)

    monkeypatch.setattr(source_sync.store, "every_copy", counted)
    return reads


def test_a_change_outside_the_items_reads_no_copy_but_its_own(
    world: _World, feed: _Feed, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [_file("doc1", DOCS, T1)]
    _turn(world)
    feed.pages["s1"] = ([_changed(_file("far", DOCS, T2), parents=[OTHER])], "s2")
    every = _counted_every_copy(monkeypatch)
    result = _turn(world)
    assert (result.failed, every, feed.id_reads) == (0, [], [])
    assert set(world.docs) == {_uri("doc1")}
    assert _detail(world)[content.FEED] == {"": "s2"}


def test_a_refused_page_token_starts_a_reconciliation(world: _World, feed: _Feed) -> None:
    world.files = [_file("doc1", DOCS, T1)]
    _turn(world)
    feed.refused.add("s1")
    world.requests.clear()
    refused = _turn(world)
    assert refused.failed == 0
    detail = _detail(world)
    assert detail.get(content.FEED) is None
    assert "change list: a page token was refused" in detail["error"]
    assert _listings(world) == []
    # The next turn lists whole again from a new token.
    feed.start = "s9"
    world.files.append(_file("doc2", DOCS, T2))
    world.upserts.clear()
    _turn(world)
    assert "modifiedTime >" not in _listings(world)[-1]
    assert [inp.source_uri for inp, _ in world.upserts] == [_uri("doc2")]
    assert _detail(world)[content.FEED] == {"": "s9"}


def test_a_reconciliation_too_long_for_a_turn_goes_on_from_where_its_listing_is_whole(
    world: _World, feed: _Feed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_source_reconcile_query_files", 2)
    world.files = [_file("doc1", DOCS, T1), _file("doc2", DOCS, T2), _file("doc3", DOCS, T3)]
    # Copies of files no longer in the folder, one stored at a revision in the first turn's
    # span and one past it.
    early, late = _stored(world, "gone1", T1), _stored(world, "gone2", T4)
    first = _turn(world)
    assert first.changed == 3
    detail = _detail(world)
    # Listed whole up to the stamp before its last file's.
    assert detail[content.RECONCILE]["after"] == T2
    assert detail[content.FEED] == {"": "s1"} and feed.read == []
    assert early not in world.docs and late in world.docs
    # The listing goes on: it has not ended.
    assert detail[passes.LISTING]["ended_at"] == ""
    # An old file edited between the turns comes in by the change list, which each turn of
    # the reconciliation reads on.
    edited = _file("doc1", DOCS, T4)
    feed.pages["s1"] = ([_changed(edited)], "s2")
    world.files[0] = edited
    second = _turn(world)
    assert second.changed == 1 and feed.read == ["s1"]
    assert f"modifiedTime > '{T2}'" in _listings(world)[-1]
    detail = _detail(world)
    assert late not in world.docs
    assert detail.get(content.RECONCILE) is None and detail[content.FEED] == {"": "s2"}
    assert detail["full_listed_at"] and detail[passes.LISTING]["ended_at"]
    _turn(world)
    assert feed.read == ["s1", "s2"]


def test_a_full_request_during_a_reconciliation_starts_it_again(
    world: _World, feed: _Feed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_source_reconcile_query_files", 2)
    world.files = [_file("doc1", DOCS, T1), _file("doc2", DOCS, T2), _file("doc3", DOCS, T3)]
    _turn(world)
    began = _detail(world)[content.RECONCILE]
    assert began["after"] == T2
    # Asked for after the reconciliation began.
    detail = {**_detail(world), "full": True, "requested_at": "2999-01-01T00:00:00.000000+00:00"}
    world.states["decks"]["detail"] = json.dumps(detail)
    feed.start = "s5"
    _turn(world)
    assert "modifiedTime >" not in _listings(world)[-1]
    again = _detail(world)
    assert again[content.RECONCILE]["after"] == T2 and again[content.FEED] == {"": "s5"}


def test_a_reconciliation_is_due_without_a_token_on_a_full_request_and_as_a_full_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = _source(
        items=[
            {"type": "folder", "id": FOLDER, "recursive": False},
            {"type": "shared_drive", "id": DRIVE},
        ]
    )
    now = datetime.now(UTC)
    fed = {content.FEED: {"": "a", DRIVE: "b"}, "full_listed_at": now.isoformat()}
    assert content.corpora(src.items) == ["", DRIVE]
    assert content.corpora([{"type": "shared_drive", "id": DRIVE}]) == [DRIVE]
    assert not content.reconcile_due(src, fed)
    # A corpus with no token: a shared drive item added since.
    assert content.reconcile_due(src, {**fed, content.FEED: {"": "a"}})
    assert content.reconcile_due(src, {**fed, "full": True})
    # As often as any folder source lists in full, so the deletion clock, dated by the last
    # full listing, stays within its bound.
    monkeypatch.setattr(settings, "knowledge_source_sync_full_interval_seconds", 86400)
    day_ago = (now - timedelta(days=1, minutes=1)).isoformat()
    assert content.reconcile_due(src, {**fed, "full_listed_at": day_ago})
    assert settings.knowledge_source_sync_full_interval_seconds < (
        settings.knowledge_source_deletion_lag_max_seconds
    )


SUB = "3SuBfOlDeRiDaBcDe"
FOLDER_MIME = "application/vnd.google-apps.folder"


def test_a_folder_moved_in_is_listed_whole_and_one_moved_out_starts_a_reconciliation(
    world: _World, feed: _Feed
) -> None:
    world.sources = [_source(items=[{"type": "folder", "id": FOLDER, "recursive": True}])]
    world.files = [_file("doc1", DOCS, T1)]
    _turn(world)
    assert _detail(world)[content.FOLDERS] == [FOLDER]
    # A subfolder moved in, with a file changed long ago: the change list names the folder
    # alone, and no listing by change time finds the file.
    world.files += [_file(SUB, FOLDER_MIME, T3, parents=[FOLDER]), _file("old", DOCS, T1)]
    feed.pages["s1"] = ([_changed(_file(SUB, FOLDER_MIME, T3))], "s2")
    world.upserts.clear()
    _turn(world)
    assert [inp.source_uri for inp, _ in world.upserts] == [_uri("old")]
    detail = _detail(world)
    assert detail[content.FOLDERS] == sorted([FOLDER, SUB]) and detail[content.FEED] == {"": "s2"}
    assert content.RECONCILE not in detail or detail[content.RECONCILE] is None
    # Moved out again: its files' copies wait for a reconciliation, which this turn starts.
    world.files = [_file("doc1", DOCS, T1)]
    world.file_answers["old"] = httpx.Response(
        200, json={**_file("old", DOCS, T1), "parents": [SUB]}
    )
    _turn(world)
    assert _detail(world)[content.RECONCILE]["after"] == ""
    assert _uri("old") in world.docs
    _turn(world)
    assert _uri("old") not in world.docs and _detail(world)[content.RECONCILE] is None


def test_a_folder_that_leaves_during_a_reconciliation_lets_it_go_on_and_another_follows(
    world: _World, feed: _Feed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_source_reconcile_query_files", 2)
    world.sources = [_source(items=[{"type": "folder", "id": FOLDER, "recursive": True}])]
    world.files = [
        _file(SUB, FOLDER_MIME, T1, parents=[FOLDER]),
        _file("old", DOCS, T1),
        _file("doc1", DOCS, T1),
        _file("doc2", DOCS, T2),
        _file("doc3", DOCS, T3),
    ]
    _turn(world)
    began = _detail(world)[content.RECONCILE]
    assert began["after"] == T2 and _detail(world)[content.FOLDERS] == sorted([FOLDER, SUB])
    # The subfolder leaves while newer files come: the reconciliation goes on from its
    # cursor.
    world.files = [f for f in world.files if f["id"] not in (SUB, "old")]
    world.files += [_file("doc4", DOCS, T4), _file("doc5", DOCS, T5)]
    world.file_answers["old"] = httpx.Response(
        200, json={**_file("old", DOCS, T1), "parents": [SUB]}
    )
    _turn(world)
    running = _detail(world)[content.RECONCILE]
    assert (running["after"], running["started_at"]) == (T4, began["started_at"])
    assert running["again"] and _uri("old") in world.docs
    # It ends whole, its full listing dated when it began, and the next one starts.
    _turn(world)
    detail = _detail(world)
    assert detail["full_listed_at"] == began["started_at"]
    assert detail[content.RECONCILE]["after"] == "" and not detail[content.RECONCILE]["again"]
    assert detail[content.FEED] == {"": "s1"} and _uri("old") in world.docs
    # Its first span retires the copy the subfolder took out of the spans already listed.
    _turn(world)
    assert _uri("old") not in world.docs


def _drive_listing(world: _World) -> None:
    """The store's listing, with the shared drive DRIVE answering 404."""
    from tests.unit.test_knowledge_source_sync import _listed_by

    def answer(request: httpx.Request) -> httpx.Response:
        world.requests.append(request)
        if request.url.params.get("driveId") == DRIVE:
            return httpx.Response(404, json={"error": {"status": "x"}})
        q = request.url.params["q"]
        after = q.split("modifiedTime > '")[1].rstrip("'") if "modifiedTime >" in q else ""
        files = [
            f for f in world.files if f["modifiedTime"] > after and _listed_by(q, f["mimeType"])
        ]
        return httpx.Response(200, json={"files": files})

    world.file_answers["files"] = answer


def test_a_shared_drive_the_account_left_holds_back_none_of_the_other_items(
    world: _World, feed: _Feed
) -> None:
    world.sources = [
        _source(
            items=[
                {"type": "folder", "id": FOLDER, "recursive": False},
                {"type": "shared_drive", "id": DRIVE},
            ]
        )
    ]
    feed.lost.add(DRIVE)
    _drive_listing(world)
    world.files = [_file("doc1", DOCS, T1)]
    _stored(world, "kept", T1)
    first = _turn(world)
    assert (first.failed, first.changed) == (0, 1)
    detail = _detail(world)
    assert "item 1: http_404" in detail["error"]
    # Nothing retires while an item is lost, and no full listing is dated: another follows.
    assert _uri("kept") in world.docs
    assert detail[content.FEED] == {"": "s1"} and content.reconcile_due(world.sources[0], detail)
    # A change list turn: the lost drive's list answers 404, the account's own reads on.
    world.states["decks"]["detail"] = json.dumps(
        {**detail, content.FEED: {"": "s1", DRIVE: "d1"}, "full_listed_at": _now()}
    )
    feed.pages["s1"] = ([_changed(_file("doc3", DOCS, T3))], "s2")
    world.upserts.clear()
    second = _turn(world)
    assert second.failed == 0 and [inp.source_uri for inp, _ in world.upserts] == [_uri("doc3")]
    assert _detail(world)[content.FEED] == {"": "s2", DRIVE: "d1"}
    assert _uri("kept") in world.docs


async def test_the_items_are_checked_each_folder_once_a_few_at_a_time_within_the_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lost = "4LoStFoLdErAbCdEf"
    folders = [f"5FoLdEr{n:010d}" for n in range(12)]
    src = _source(
        items=[
            *({"type": "folder", "id": f, "recursive": False} for f in folders),
            {"type": "folder", "id": lost, "recursive": False},
            {"type": "folder", "id": lost, "recursive": True},
            {"type": "shared_drive", "id": DRIVE},
        ]
    )
    checked: list[str] = []
    running = most = 0

    async def require_folder(token: Any, folder_id: str) -> dict[str, Any]:
        nonlocal running, most
        checked.append(folder_id)
        running += 1
        most = max(most, running)
        await asyncio.sleep(0)
        running -= 1
        if folder_id == lost:
            raise gdrive.NotFound(f"folder {folder_id}", status=404)
        return {}

    async def require_drive(token: Any, drive_id: str) -> None:
        checked.append(drive_id)

    monkeypatch.setattr(gdrive, "require_folder", require_folder)
    monkeypatch.setattr(gdrive, "require_drive", require_drive)
    listing = source_gdrive_items.Listing()
    await content._note_lost_items("token", src, listing, lambda: False)
    assert sorted(checked) == sorted([*folders, lost, DRIVE])
    assert most == source_sync._CHECKS_AT_ONCE
    # Both items that name the lost folder are noted lost.
    assert listing.lost_item and listing.notes == ["item 12: http_404", "item 13: http_404"]
    # With the pass out of time nothing is checked, and the listing runs out.
    checked.clear()
    late = source_gdrive_items.Listing()
    await content._note_lost_items("token", src, late, lambda: True)
    assert checked == [] and late.ran_out and not late.lost_item
    # A lost folder in the first batch ends the checks with that batch, as a full turn's do.
    first = _source(items=[src.items[12], *src.items[:12]])
    listing = source_gdrive_items.Listing()
    await content._note_lost_items("token", first, listing, lambda: False)
    assert checked == [lost, *folders[: source_sync._CHECKS_AT_ONCE - 1]]
    assert listing.notes == ["item 0: http_404"]

    # A batch that meets a rate limit and mirror readiness not green waits for readiness.
    async def not_serving(token: Any, folder_id: str) -> dict[str, Any]:
        if folder_id == folders[0]:
            raise gdrive.RateLimited("slow down", status=429)
        if folder_id == folders[1]:
            raise mirror_readiness.NotServing()
        return {}

    monkeypatch.setattr(gdrive, "require_folder", not_serving)
    with pytest.raises(mirror_readiness.NotServing):
        await content._note_lost_items("token", src, source_gdrive_items.Listing(), lambda: False)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def test_a_reconciliation_retires_each_span_past_a_cut_walk(
    world: _World, feed: _Feed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_source_reconcile_query_files", 2)
    monkeypatch.setattr(source_gdrive_items, "MAX_WALK_FOLDERS", 0)
    world.sources = [_source(items=[{"type": "folder", "id": FOLDER, "recursive": True}])]
    world.files = [
        _file(SUB, FOLDER_MIME, T1, parents=[FOLDER]),
        _file("doc1", DOCS, T1),
        _file("doc2", DOCS, T2),
        _file("doc3", DOCS, T3),
    ]
    gone = _stored(world, "gone1", T1)
    _turn(world)
    detail = _detail(world)
    assert detail[content.RECONCILE]["after"] == T2 and detail[content.FOLDERS] is None
    # The lookup finds the file deleted: past a cut walk the store's word retires it.
    assert gone not in world.docs


async def test_the_accounts_own_corpus_leaves_a_named_drives_files_to_that_drive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = _source(
        items=[
            {"type": "folder", "id": FOLDER, "recursive": False},
            {"type": "shared_drive", "id": DRIVE},
        ]
    )
    in_drive = _changed(_file("indrive", DOCS, T2), driveId=DRIVE)
    in_folder = _changed(_file("infolder", DOCS, T2))
    pages = {
        "": gdrive.ChangePage([in_drive, in_folder], "a2", True),
        DRIVE: gdrive.ChangePage([in_drive], "d2", True),
    }
    limits: list[int] = []

    async def changes(token: Any, page_token: str, *, drive_id: str, limit: int) -> Any:
        limits.append(limit)
        return pages[drive_id]

    monkeypatch.setattr(gdrive, "changes", changes)
    monkeypatch.setattr(settings, "content_source_feed_changes_per_turn", 1000)
    noted: list[str] = []
    real = content._Feed.note

    def note(self: content._Feed, change: Any, listing: Any) -> None:
        noted.append(change["fileId"])
        real(self, change, listing)

    monkeypatch.setattr(content._Feed, "note", note)
    feed = content._Feed({"": "a1", DRIVE: "d1"})
    listing = source_gdrive_items.Listing(mime_types=[DOCS], folders={FOLDER}, drives={DRIVE})
    await content._read("tok", src, feed, listing, skip=set())
    # Each file once: the drive's own corpus reports its file.
    assert noted == ["infolder", "indrive"] and sorted(feed.changed) == ["indrive", "infolder"]
    assert feed.read_on == {"": "a2", DRIVE: "d2"} and limits == [500, 500]


@pytest.mark.usefixtures("draw_scope")
def test_the_change_list_reads_page_by_page_to_its_new_start_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pages = {
        "a": {"changes": [{"fileId": "f1"}], "nextPageToken": "b"},
        "b": {"changes": [{"fileId": "f2"}, {"fileId": "f3"}], "newStartPageToken": "z"},
    }
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=pages[request.url.params["pageToken"]])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(gdrive, "get_client", lambda: client)
    page = asyncio.run(gdrive.changes("tok", "a", drive_id="0AbCdEfGhIjKlMn", pace_s=0, limit=10))
    assert page == gdrive.ChangePage([{"fileId": f} for f in ("f1", "f2", "f3")], "z", True)
    params = seen[0].url.params
    assert {k: params[k] for k in ("driveId", "includeRemoved", "includeItemsFromAllDrives")} == {
        "driveId": "0AbCdEfGhIjKlMn",
        "includeRemoved": "true",
        "includeItemsFromAllDrives": "true",
    }
    assert [r.url.params["pageToken"] for r in seen] == ["a", "b"]
    # Past its bound a read stops at the next page's token.
    cut = asyncio.run(gdrive.changes("tok", "a", pace_s=0, limit=0))
    assert cut == gdrive.ChangePage([{"fileId": "f1"}], "b", False)
    assert "driveId" not in seen[-1].url.params


@pytest.mark.usefixtures("draw_scope")
def test_a_change_list_read_goes_on_at_its_bound_and_asks_for_a_thousand_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read with exactly `limit` changes in asks for the next page and stops at the
    request that passes the bound, and each request asks for 1,000 changes: a read holds at
    most `limit` and 1,000 more. Fails when a read stops at its bound, or a request asks for
    another page size."""
    pages = {
        "a": {"changes": [{"fileId": "f1"}, {"fileId": "f2"}], "nextPageToken": "b"},
        "b": {"changes": [{"fileId": "f3"}], "nextPageToken": "c"},
    }
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=pages[request.url.params["pageToken"]])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(gdrive, "get_client", lambda: client)
    page = asyncio.run(gdrive.changes("tok", "a", pace_s=0, limit=2))
    assert page == gdrive.ChangePage([{"fileId": f} for f in ("f1", "f2", "f3")], "c", False)
    sent = [(r.url.params["pageToken"], r.url.params["pageSize"]) for r in seen]
    assert sent == [("a", "1000"), ("b", "1000")]


@pytest.mark.usefixtures("draw_scope")
@pytest.mark.parametrize("status", [400, 410])
def test_a_page_token_the_store_no_longer_honours_is_refused(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(status, json={}))
    )
    monkeypatch.setattr(gdrive, "get_client", lambda: client)
    with pytest.raises(gdrive.PageTokenRefused):
        asyncio.run(gdrive.changes("tok", "a", pace_s=0, limit=10))


@pytest.mark.usefixtures("draw_scope")
def test_a_shared_drive_the_account_left_is_not_found_not_a_refused_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    monkeypatch.setattr(gdrive, "get_client", lambda: client)
    with pytest.raises(gdrive.NotFound) as raised:
        asyncio.run(gdrive.changes("tok", "a", drive_id=DRIVE, pace_s=0, limit=10))
    assert not isinstance(raised.value, gdrive.PageTokenRefused)


@pytest.mark.usefixtures("draw_scope")
def test_a_failing_change_list_is_no_refused_token(monkeypatch: pytest.MonkeyPatch) -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    monkeypatch.setattr(gdrive, "get_client", lambda: client)
    with pytest.raises(gdrive.VendorError) as raised:
        asyncio.run(gdrive.changes("tok", "a", pace_s=0, limit=10))
    assert not isinstance(raised.value, gdrive.PageTokenRefused)


async def test_a_capped_listing_notes_where_it_is_whole_and_pages_on_past_one_stamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files: list[dict[str, Any]] = []
    pages: list[int] = []

    async def list_all(*a: Any, until: Any = None, **kw: Any) -> Any:
        # A query reads a page of one file at a time until `until` holds for what it found.
        found: list[dict[str, Any]] = []
        for f in files:
            found.append(f)
            pages.append(1)
            if until is not None and until(found):
                break
        return found, True

    monkeypatch.setattr(gdrive, "list_all", list_all)
    items = [{"type": "folder", "id": FOLDER, "recursive": False}]
    files[:] = [_file(f"d{n}", DOCS, stamp) for n, stamp in enumerate((T1, T2, T3, T3, T4))]
    listing = await source_gdrive_items.list_items("tok", items, ["docs"], cap=2, pace_s=0)
    assert listing.cut_at == T2 and [f["id"] for f in listing.files] == ["d0", "d1", "d2"]
    # The files past the cap share one stamp: the query pages on to the first later one,
    # and no further.
    files[:] = [*(_file(f"d{n}", DOCS, T3) for n in range(5)), _file("d5", DOCS, T4)]
    files.append(_file("d6", DOCS, T4))
    pages.clear()
    listing = await source_gdrive_items.list_items("tok", items, ["docs"], cap=2, pace_s=0)
    assert listing.cut_at == T3 and len(listing.files) == 6 and len(pages) == 6
    # One stamp to the query's end: whole.
    files[:] = [_file(f"d{n}", DOCS, T3) for n in range(5)]
    listing = await source_gdrive_items.list_items("tok", items, ["docs"], cap=2, pace_s=0)
    assert listing.cut_at == "" and len(listing.files) == 5
    # Under the cap a listing is whole.
    files[:] = files[:2]
    listing = await source_gdrive_items.list_items("tok", items, ["docs"], cap=2, pace_s=0)
    assert listing.cut_at == "" and len(listing.files) == 2
    with pytest.raises(ValueError):
        await source_gdrive_items.list_items("tok", items, ["docs"], cap=2, limit=5)

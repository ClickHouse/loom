"""A repository of a tracker record bound to the knowledge table source that reads its
documents follows that source's retention and first-run window: a sync of a repository
that holds no row scans each stream from the source's floor and writes no row from before
it, a stream of a repository that holds rows writes no row past retention, and the run
retires the stored items past retention, documents as tombstones before their rows, each
page under its audit row. The record is a clickhouse-local database; the sources, their
controls, their holds and the audit log are fakes."""

import hashlib
import json
import math
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    assigned_uri,
    encode_assigned_source,
)
from server.knowledge.domain.legal_holds import EMPTY, HeldSet, HoldsUnreadable
from server.knowledge.domain.source_controls import Controls, ControlsUnreadable
from server.knowledge.domain.sources import NAMESPACE_ACCESS
from server.tracker.app import github_feed as app
from server.tracker.domain import github_feed as domain
from server.tracker.domain import linear_feed as linear_domain
from server.tracker.store import github_feed as store
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_feed_documents import (
    IDENTITY,
    NOW,
    OWNER,
    TARGET,
    _comment,
    _issue,
    needs_clickhouse,
)
from tests.unit.test_feed_documents import local as local

REPO = "widgets/repo"
# A second repository of the record, read by a source of its own.
OTHER = "widgets/other"
# A Linear team of the record.
TEAM, TEAM_ID = "acme/ENG", "6f1d3c1e-2b9a-4c47-9a2e-0d6f2f1b8a11"
ALLOWED = {REPO, OTHER, TEAM}
STREAMS = ("items", "comments", "review_comments")
# Item times: past retention, inside it but before the first-run window, and recent.
OLD, MID, NEW = NOW - timedelta(days=400), NOW - timedelta(days=200), NOW - timedelta(days=1)
CUTOFF = NOW - timedelta(days=365)
# The window counts 100 days back from the source's creation, 10 days ago.
FLOOR = NOW - timedelta(days=110)


def _source(
    reader: str = "table",
    source_id: str = "22222222-2222-4333-8444-555555555555",
    *,
    name: str = "records",
    item: str = REPO,
):
    config = AssignedSourceConfig(
        version=1,
        reader=reader,
        ref="records-1",
        generation=1,
        profile_digest="ab" * 32,
        selection="listed",
        changed_since=False,
        max_documents=100,
        paused=False,
    )
    src = encode_assigned_source(
        org="team",
        namespace="docs",
        name=name,
        source_id=source_id,
        worker_subject="sa:worker",
        registrant="sa:control",
        access=NAMESPACE_ACCESS,
        config=config,
        items=(AssignedItem(id=item),),
    )
    return replace(src, created_at=NOW - timedelta(days=10))


SOURCE = _source()
CONTROLS = Controls(SOURCE.source_id, retention_days=365, backfill_days=100)
# The same window with no retention: the floor is the window's start, and nothing retires.
WINDOW_ONLY = Controls(SOURCE.source_id, backfill_days=100)
# A legal hold on the copy of issue 4.
HELD = HeldSet({}, {assigned_uri(SOURCE.source_id, f"{REPO}#4"): (1,)})


def _pull(number, at, **data):
    stamp = at.isoformat()
    data = dict(number=number, title="Change", created_at=stamp, updated_at=stamp) | data
    return domain.item_row(REPO, data, is_pr=True) | {"is_private": 0}


def _raw(number, at):
    """An issue as the provider lists it."""
    stamp = at.isoformat()
    return dict(
        number=number, title=f"Issue {number}", body="Body", created_at=stamp, updated_at=stamp
    )


def _raw_comment(ident, number, at):
    stamp = at.isoformat()
    return dict(
        id=ident,
        issue_url=f"https://api.github.com/repos/{REPO}/issues/{number}",
        body=f"reply {ident}",
        user={"login": "octo"},
        created_at=stamp,
        updated_at=stamp,
    )


@pytest.fixture
async def world(local, monkeypatch):
    """The record of the current version with a repository that holds a sealed token, and
    the source, controls, holds and audit log it reads in the deployment."""
    state = SimpleNamespace(
        record=local,
        sources={SOURCE.name: SOURCE},
        controls=CONTROLS,
        held=HELD,
        audit_error=None,
        audits=[],
        events=[],
        since={},
        pages=dict.fromkeys(STREAMS, []),
        # The streams whose scan stops at its page budget.
        cut=set(),
        said=[],
    )

    @asynccontextmanager
    async def fence(name, **kwargs):
        yield lambda uncertain: None

    async def source(org, namespace, name):
        src = state.sources.get(name)
        return src if src and (org, namespace) == (src.org, src.namespace) else None

    async def controls(src):
        if isinstance(state.controls, Exception):
            raise state.controls
        return state.controls

    async def held_set(org, namespace):
        assert (org, namespace) == ("team", "docs")
        if isinstance(state.held, Exception):
            raise state.held
        return state.held

    async def emit(event, **fields):
        state.events.append("audit")
        if state.audit_error is not None:
            raise state.audit_error
        state.audits.append((event, fields))

    def recorded(name):
        real = getattr(store, name)

        async def call(*args):
            state.events.append(name)
            await real(*args)

        return call

    async def pages(repo, token, stream, since, *, max_pages):
        state.since[stream] = since
        if isinstance(state.pages[stream], Exception):
            raise state.pages[stream]
        return app.provider.Batch(state.pages[stream], stream not in state.cut)

    async def pull_request(repo, token, number):
        return next(i for i in state.pages["items"] if i["number"] == number)

    monkeypatch.setattr(app, "fenced", fence)
    monkeypatch.setattr(app, "utc_now", lambda: NOW)
    monkeypatch.setattr(app, "resealed", lambda purpose, token: None)
    monkeypatch.setattr(app, "unseal", lambda purpose, token: "read-only-secret")
    current = dict(org="team", owner_uuid=OWNER, schema_version=app.SCHEMA_VERSION)
    monkeypatch.setattr(store, "owner", AsyncMock(return_value=current))
    monkeypatch.setattr(store, "database_uuid", AsyncMock(return_value=TARGET))
    monkeypatch.setattr(store, "tombstone_documents", recorded("tombstone_documents"))
    monkeypatch.setattr(store, "delete_items", recorded("delete_items"))
    monkeypatch.setattr(app.read_item, "source", source)
    monkeypatch.setattr(app.source_controls, "controls_for_turn", controls)
    monkeypatch.setattr(app.legal_holds, "held_set", held_set)
    monkeypatch.setattr(app.audit, "emit_strict", emit)
    state.metadata = AsyncMock(return_value=dict(id=7, full_name=REPO, private=False))
    monkeypatch.setattr(app.provider, "metadata", state.metadata)
    monkeypatch.setattr(app.provider, "pages", pages)
    monkeypatch.setattr(app.provider, "pull_request", pull_request)
    repository = await store.repository(local, "team", REPO)
    later = NOW + timedelta(seconds=1)
    await local.insert(
        "feed_repositories",
        [repository | {"token_enc": "sealed", "max_pages": 10, "version": later}],
    )
    return state


async def _seed(record):
    """What the record held before it followed the source: issue 1 past retention with a
    comment, issue 2 recent with one, change request 3 past retention with a review
    comment, and issue 4, held, past retention with a comment; the documents of the
    issues."""
    issues = [_issue(1, updated_at=OLD.isoformat()), _issue(2, updated_at=NEW.isoformat())]
    issues.append(_issue(4, updated_at=OLD.isoformat()))
    await record.insert("feed_issues", [row | IDENTITY for row in issues])
    await record.insert("feed_prs", [_pull(3, OLD) | IDENTITY])
    comments = [_comment(10, OLD, "old reply"), _comment(11, NEW, "new reply", number=2)]
    comments += [
        _comment(30, OLD, "inline", number=3) | {"review": 1},
        _comment(40, OLD, "held reply", number=4),
    ]
    await record.insert("feed_comments", [row | IDENTITY for row in comments])
    await app._compose(
        record,
        app._PROVIDERS["github"],
        IDENTITY,
        [1, 2, 4],
        private=False,
        observed=NOW,
        ignored=domain.Filters(),
    )


async def _follow(state, **changes):
    options = dict(
        org="team",
        owner_uuid=OWNER,
        repo=REPO,
        allowed_repos=ALLOWED,
        namespace="docs",
        name="records",
        deletes=True,
    )
    return await app.follow(state.record, **(options | changes))


async def _sync(state, deletes=True, repo=REPO):
    return await app.sync(
        state.record,
        org="team",
        owner_uuid=OWNER,
        repo=repo,
        allowed_repos=ALLOWED,
        say=state.said.append,
        deletes=deletes,
    )


async def _numbers(record, table, column="number"):
    rows = await record.query_all(
        f"SELECT toUInt64({column}) AS n FROM {table} FINAL WHERE org = 'team' ORDER BY n"
    )
    return [int(row["n"]) for row in rows]


async def _versions(record):
    """Every row's key and version: equal answers mean nothing was written."""
    return [
        await record.query_all(f"SELECT * FROM {table} FINAL ORDER BY version")
        for table in store.TABLES
        if table != "feed_owner"
    ]


DOCUMENTS = (
    "SELECT item_id, title, body, link, tags, content_sha256, deleted, changed_at "
    "FROM documents ORDER BY item_id"
)
# Every column of one stored document, as its latest version holds it.
DOCUMENT_ROW = (
    "SELECT * FROM feed_documents FINAL "
    "WHERE repository = {repo:String} AND number = {number:UInt64}"
)


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_first_run_reads_from_the_floor_and_stores_nothing_older(world):
    """A repository that holds no row starts each stream at the later of the cut-off and
    the window's start, and stores no row the provider returns from before it."""
    await _follow(world)
    world.pages = {
        "items": [_raw(5, OLD), _raw(6, NEW), _raw(7, MID)],
        "comments": [_raw_comment(50, 5, OLD), _raw_comment(60, 6, NEW), _raw_comment(70, 7, MID)],
        "review_comments": [],
    }
    counts = await _sync(world)
    assert counts == dict(items=3, comments=3, review_comments=0, retired=0)
    assert world.since == dict.fromkeys(STREAMS, FLOOR)
    assert await _numbers(world.record, "feed_issues") == [6]
    assert await _numbers(world.record, "feed_comments", "comment_id") == [60]
    assert world.events == [] and world.audits == []


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_bound_sync_reads_from_the_cut_off_and_retires_what_is_past_retention(world):
    await _seed(world.record)
    before = {row["item_id"]: row for row in await world.record.query_all(DOCUMENTS)}
    earlier = await world.record.query_one(DOCUMENT_ROW, {"repo": REPO, "number": 1})
    assert earlier["title"] and earlier["body"] and earlier["deleted"] == 0
    followed = await _follow(world, repo=REPO.upper(), name=" Records ")
    assert followed == {"repository": REPO, "follows": "docs/records"}
    # The provider's pages hold items past retention, which the scan does not write.
    world.pages = {
        "items": [_raw(5, OLD), _raw(6, NEW), _raw(7, MID)],
        "comments": [_raw_comment(50, 5, OLD), _raw_comment(60, 6, NEW), _raw_comment(20, 2, MID)],
        "review_comments": [],
    }
    counts = await _sync(world)
    assert counts == dict(items=3, comments=3, review_comments=0, retired=2)
    # Every stream had no cursor, and the record holds rows of each: each started at the
    # cut-off, not the window's start, since an item it holds may have changed before the
    # window.
    assert world.since == dict.fromkeys(STREAMS, CUTOFF)

    # Issue 1 and change request 3 are retired with their comments; the held issue 4 stays.
    assert await _numbers(world.record, "feed_issues") == [2, 4, 6, 7]
    assert await _numbers(world.record, "feed_prs") == []
    assert await _numbers(world.record, "feed_comments", "comment_id") == [11, 20, 40, 60]
    documents = {row["item_id"]: row for row in await world.record.query_all(DOCUMENTS)}
    assert sorted(documents) == [f"{REPO}#{n}" for n in (1, 2, 4, 6, 7)]
    # The tombstone keeps every column of the earlier version but the text, the labels,
    # the hash, the omitted comments and the mark, and the documents view reads it deleted.
    tombstone = await world.record.query_one(DOCUMENT_ROW, {"repo": REPO, "number": 1})
    assert tombstone["version"] > earlier["version"]
    assert {column: tombstone[column] for column in store.DOCUMENT_COLUMNS} == {
        column: earlier[column] for column in store.DOCUMENT_COLUMNS
    } | {
        "title": "",
        "body": "",
        "link": "",
        "labels": [f"repository:{REPO}"],
        "content_sha256": hashlib.sha256(b"").hexdigest(),
        "comments_omitted": 0,
        "deleted": 1,
    }
    assert {key: documents[f"{REPO}#1"][key] for key in ("tags", "deleted")} == {
        "tags": [f"repository:{REPO}", "state:open"],
        "deleted": 1,
    }
    # A plain read of the table finds the tombstone alone: no earlier version keeps text.
    versions = await world.record.query_all(
        "SELECT title, deleted FROM feed_documents WHERE number = 1 AND repository = {repo:String}",
        {"repo": REPO},
    )
    assert versions == [{"title": "", "deleted": 1}]
    assert documents[f"{REPO}#4"] == before[f"{REPO}#4"]
    assert [documents[f"{REPO}#{n}"]["deleted"] for n in (2, 6, 7)] == [0, 0, 0]

    # One page: its audit row, then its tombstones, then its deletes.
    assert world.events == ["audit", "tombstone_documents", "delete_items"]
    assert world.audits == [
        (
            "tracker.feed.retired",
            dict(
                org="team",
                namespace="docs",
                actor="process:tracker-github-feed",
                subject={
                    "source": "records",
                    "repository": REPO,
                    "items": 2,
                    "cutoff": "2024-01-03T00:00:00.000Z",
                    "mechanism": "retention",
                },
            ),
        )
    ]
    assert world.said == ["retired 2 items past retention"]


async def _stored_past_retention(record, **repository):
    """Issue 7, stored as last updated past retention with its document, and the
    repository row as `repository` changes it."""
    private = repository.get("is_private", 0)
    issue = _issue(7, updated_at=OLD.isoformat()) | IDENTITY | {"is_private": private}
    await record.insert("feed_issues", [issue])
    await app._compose(
        record,
        app._PROVIDERS["github"],
        IDENTITY,
        [7],
        private=bool(private),
        observed=NOW,
        ignored=domain.Filters(),
    )
    row = await store.repository(record, "team", REPO)
    later = NOW + timedelta(seconds=2)
    await record.insert("feed_repositories", [row | repository | {"version": later}])


async def _closed_at_mid(world):
    """Issue 7 reads its latest version, closed at MID, and nothing was retired."""
    stored = await world.record.query_all(
        "SELECT closed_at, updated_at FROM feed_issues FINAL WHERE number = 7"
    )
    times = [(domain.utc(row["closed_at"]), domain.utc(row["updated_at"])) for row in stored]
    assert times == [(MID, MID)]
    (document,) = await world.record.query_all(DOCUMENTS)
    assert document["deleted"] == 0 and "state:closed" in document["tags"]
    assert world.events == [] and world.audits == []


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_stream_with_a_cursor_writes_what_it_reads_but_rows_past_the_cut_off(world):
    """A stream that resumes from a cursor older than the cut-off, as after a paused job,
    stores an update made since to an issue stored past retention, so the issue reads its
    latest version and is not retired for the earlier one, and stores no row it reads
    from before the cut-off."""
    cursor = NOW - timedelta(days=500)
    await _stored_past_retention(
        world.record, cursors=json.dumps(dict.fromkeys(STREAMS, cursor.isoformat()))
    )
    await _follow(world)
    # Issue 7 was closed and answered after the cut-off and before the window's start;
    # issue 8 and its comment are past retention.
    world.pages = {
        "items": [_raw(7, MID) | {"state": "closed", "closed_at": MID.isoformat()}, _raw(8, OLD)],
        "comments": [_raw_comment(70, 7, MID), _raw_comment(80, 8, OLD)],
        "review_comments": [],
    }
    counts = await _sync(world)
    assert counts == dict(items=2, comments=2, review_comments=0, retired=0)
    assert world.since == dict.fromkeys(STREAMS, cursor)
    assert await _numbers(world.record, "feed_issues") == [7]
    assert await _numbers(world.record, "feed_comments", "comment_id") == [70]
    await _closed_at_mid(world)


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_run_whose_scan_stopped_at_its_page_budget_retires_nothing(world):
    """A scan cut at its page budget leaves later updates unread: issue 7, stored past
    retention, was updated since, beyond the cut page, so the run retires nothing and
    writes no audit row. The run that reads every stream up to now reads the update and
    retires only the change request that is past retention."""
    cursor = NOW - timedelta(days=500)
    await _stored_past_retention(
        world.record, cursors=json.dumps(dict.fromkeys(STREAMS, cursor.isoformat()))
    )
    await world.record.insert("feed_prs", [_pull(3, OLD) | IDENTITY])
    await _follow(world)
    world.pages = {"items": [_raw(8, MID)], "comments": [], "review_comments": []}
    world.cut = {"items"}
    counts = await _sync(world)
    assert counts == dict(items=1, comments=0, review_comments=0, retired=0)
    assert world.said == ["retirement waits for a run that reads every stream up to now"]
    assert world.events == [] and world.audits == []
    assert await _numbers(world.record, "feed_issues") == [7, 8]
    assert await _numbers(world.record, "feed_prs") == [3]
    documents = await world.record.query_all(DOCUMENTS)
    assert [row["deleted"] for row in documents] == [0, 0]

    world.pages["items"], world.cut = [_raw(7, NEW)], set()
    counts = await _sync(world)
    assert counts == dict(items=1, comments=0, review_comments=0, retired=1)
    assert world.since["items"] == MID
    assert await _numbers(world.record, "feed_issues") == [7, 8]
    assert await _numbers(world.record, "feed_prs") == []
    assert [fields["subject"]["items"] for _, fields in world.audits] == [1]


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_replay_of_a_repository_that_holds_rows_reads_from_the_cut_off(world):
    """A private repository seen public scans every stream again with no cursor. It holds
    issues, so `items` starts at the cut-off, not the window's start: an update made
    between its last scan and the window to an issue stored past retention is read, and
    the issue is not retired for its earlier version. It holds no comment, so the comment
    streams start at the window."""
    cursors = json.dumps(dict.fromkeys(STREAMS, OLD.isoformat()))
    await _stored_past_retention(world.record, is_private=1, cursors=cursors)
    await _follow(world)
    world.pages = {
        "items": [_raw(7, MID) | {"state": "closed", "closed_at": MID.isoformat()}],
        "comments": [],
        "review_comments": [],
    }
    counts = await _sync(world)
    assert counts == dict(items=1, comments=0, review_comments=0, retired=0)
    assert world.since == dict(items=CUTOFF, comments=FLOOR, review_comments=FLOOR)
    await _closed_at_mid(world)


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_replay_under_a_window_alone_starts_at_the_window(world):
    """With no retention nothing retires, so a replayed repository that holds rows starts
    each stream at the window's start, not at the start of its history."""
    world.controls = WINDOW_ONLY
    cursors = json.dumps(dict.fromkeys(STREAMS, OLD.isoformat()))
    await _stored_past_retention(world.record, is_private=1, cursors=cursors)
    await _follow(world)
    counts = await _sync(world)
    assert counts == dict(items=0, comments=0, review_comments=0, retired=0)
    assert world.since == dict.fromkeys(STREAMS, FLOOR)
    assert await _numbers(world.record, "feed_issues") == [7]


@needs_clickhouse
@pytest.mark.asyncio
@pytest.mark.parametrize("controls", [CONTROLS, WINDOW_ONLY], ids=["retention", "window"])
async def test_a_stream_a_cut_first_run_left_without_rows_starts_at_the_floor(world, controls):
    """A first run cut after `items` published leaves the comment streams with no cursor
    and no row. The next run starts them at the floor, not at the cut-off or the start of
    the history, though the repository now holds an issue."""
    world.controls = controls
    await _follow(world)
    world.pages = {
        "items": [_raw(6, NEW)],
        "comments": app.provider.FeedProviderError("provider status 502"),
        "review_comments": [],
    }
    with pytest.raises(app.provider.FeedProviderError):
        await _sync(world)
    assert world.since == dict(items=FLOOR, comments=FLOOR)
    assert await _numbers(world.record, "feed_issues") == [6]
    world.since = {}
    world.pages = {
        "items": [],
        "comments": [_raw_comment(50, 5, OLD), _raw_comment(60, 6, NEW)],
        "review_comments": [],
    }
    counts = await _sync(world)
    assert counts == dict(items=0, comments=2, review_comments=0, retired=0)
    # `items` goes on from its cursor.
    assert world.since == dict(items=NEW, comments=FLOOR, review_comments=FLOOR)
    assert await _numbers(world.record, "feed_comments", "comment_id") == [60]


def _linear_issue(number, at):
    """An issue of the Linear team TEAM as its provider lists it."""
    stamp = at.isoformat()
    return dict(
        id=f"issue-{number}",
        number=number,
        title=f"Issue {number}",
        createdAt=stamp,
        updatedAt=stamp,
        team={"id": TEAM_ID},
    )


@needs_clickhouse
@pytest.mark.asyncio
@pytest.mark.parametrize("controls", [CONTROLS, WINDOW_ONLY], ids=["retention", "window"])
async def test_a_linear_stream_whose_scan_finds_nothing_starts_at_the_floor_again(
    world, monkeypatch, controls
):
    """A Linear scan that finds nothing keeps no cursor. A team with an issue inside the
    window and no comment there asks its comments from the floor at each run, though it
    holds an issue from the first."""
    configured = await store.repository(world.record, "team", REPO)
    identity = app.identity("team", app._PROVIDERS["linear"].actor) | {"repository": TEAM}
    await world.record.insert("feed_providers", [identity | {"provider": "linear"}])
    team = configured | identity
    team |= dict(
        repository_id=linear_domain.folded_id("team", TEAM_ID),
        is_private=1,
        revision=uuid.uuid4(),
        version=NOW + timedelta(seconds=2),
    )
    await world.record.insert("feed_repositories", [team])
    nodes = [{"id": TEAM_ID, "key": "ENG", "archivedAt": None}]
    found = {"organization": {"urlKey": "acme"}, "teams": {"nodes": nodes}}
    monkeypatch.setattr(app.linear_feed.client, "team", AsyncMock(return_value=found))

    async def pages(api_key, stream, team_id, since, until, *, max_pages):
        world.since[stream] = since
        return app.provider.Batch(world.pages[stream], True)

    monkeypatch.setattr(app.linear_feed.client, "pages", pages)
    world.controls = controls
    team_source = "44444444-2222-4333-8444-555555555555"
    world.sources["team"] = _source(source_id=team_source, name="team", item=TEAM)
    await _follow(world, repo=TEAM, name="team")
    world.pages = {"items": [_linear_issue(6, NEW)], "comments": []}
    for since in (FLOOR, NEW):
        world.since = {}
        assert await _sync(world, repo=TEAM) == dict(items=1, comments=0, retired=0)
        assert world.since == dict(items=since, comments=FLOOR)
    assert await _numbers(world.record, "feed_issues") == [6]


@needs_clickhouse
@pytest.mark.asyncio
async def test_retirement_goes_a_page_at_a_time_past_held_items_and_stops_at_its_bound(
    world, monkeypatch
):
    monkeypatch.setattr(app, "DOCUMENT_BATCH", 2)
    monkeypatch.setattr(app, "RETIRE_PER_TURN", 3)
    issues = [_issue(n, updated_at=(OLD + timedelta(hours=n)).isoformat()) for n in range(1, 6)]
    issues += [_issue(9, updated_at=NEW.isoformat())]
    await world.record.insert("feed_issues", [row | IDENTITY for row in issues])
    spec = app._PROVIDERS["github"]
    await app._compose(
        world.record,
        spec,
        IDENTITY,
        [1, 2, 3, 4, 5, 9],
        private=False,
        observed=NOW,
        ignored=domain.Filters(),
    )
    await _follow(world)
    # A hold on the copy of issue 2, which the first page holds.
    world.held = HeldSet({}, {assigned_uri(SOURCE.source_id, f"{REPO}#2"): (1,)})
    retention = app.FeedRetention(SOURCE, CUTOFF, FLOOR)

    async def retire(until=math.inf):
        return await app._retire(
            world.record, spec, "team", REPO, OWNER, TARGET, retention, resume_until=until
        )

    assert await retire() == 3
    assert [fields["subject"]["items"] for _, fields in world.audits] == [1, 2]
    assert await _numbers(world.record, "feed_issues") == [2, 5, 9]
    # The next run takes the rest; then only the held issue is past retention.
    assert await retire() == 1
    assert await retire() == 0
    assert await _numbers(world.record, "feed_issues") == [2, 9]
    assert [fields["subject"]["items"] for _, fields in world.audits] == [1, 2, 1]
    # A run whose turn has ended starts no page; a source held whole retires nothing.
    await world.record.insert("feed_issues", [_issue(6, updated_at=OLD.isoformat()) | IDENTITY])
    assert await retire(until=0) == 0
    world.held = HeldSet({"records": (2,)}, {})
    assert await retire() == 0
    assert await _numbers(world.record, "feed_issues") == [2, 6, 9]


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_repository_with_no_row_before_the_cut_off_lists_no_page(world, monkeypatch):
    """With no version of any row before the cut-off, nothing is past it and the merging
    listing is not read; one earlier version of a row before it is enough to list."""
    await world.record.insert("feed_issues", [_issue(2, updated_at=NEW.isoformat()) | IDENTITY])
    await world.record.insert("feed_comments", [_comment(11, NEW, "reply", number=2) | IDENTITY])
    await _follow(world)
    listed = []
    expired_items = store.expired_items

    async def listing(*args):
        listed.append(args[2])
        return await expired_items(*args)

    monkeypatch.setattr(store, "expired_items", listing)
    retention = app.FeedRetention(SOURCE, CUTOFF, FLOOR)

    async def retire():
        return await app._retire(
            world.record,
            app._PROVIDERS["github"],
            "team",
            REPO,
            OWNER,
            TARGET,
            retention,
            resume_until=math.inf,
        )

    assert await retire() == 0
    assert listed == []
    # An earlier version of the reply, from before the cut-off: the run lists, and keeps
    # the issue, whose latest reply is recent.
    earlier = _comment(11, OLD, "first reply", number=2) | IDENTITY | {"version": NOW}
    await world.record.insert("feed_comments", [earlier])
    assert await retire() == 0
    assert listed == [REPO]
    assert await _numbers(world.record, "feed_issues") == [2]
    assert world.audits == []


async def _bindings(record):
    """Every column of the record's bindings as the last write left them, the version apart,
    and that version."""
    rows = await record.query_all("SELECT * FROM feed_retention FINAL ORDER BY repository")
    return [{k: v for k, v in row.items() if k != "version"} for row in rows], [
        row["version"] for row in rows
    ]


# The binding `follow` writes for REPO.
BOUND = app.identity("team") | dict(
    repository=REPO,
    source_namespace="docs",
    source_name="records",
    source_id=SOURCE.source_id,
    deleted=0,
)


@needs_clickhouse
@pytest.mark.asyncio
async def test_each_page_reads_the_binding_and_the_holds_again(world, monkeypatch):
    """A hold placed during a run keeps its issue from the next page on, and a binding
    cleared, or moved to another source, ends the run at the next page."""
    monkeypatch.setattr(app, "DOCUMENT_BATCH", 1)
    issues = [_issue(n, updated_at=(OLD + timedelta(hours=n)).isoformat()) for n in range(1, 5)]
    await world.record.insert("feed_issues", [row | IDENTITY for row in issues])
    spec = app._PROVIDERS["github"]
    await app._compose(
        world.record,
        spec,
        IDENTITY,
        [1, 2, 3, 4],
        private=False,
        observed=NOW,
        ignored=domain.Filters(),
    )
    await _follow(world)
    world.held = EMPTY

    async def hold_issue_2():
        world.held = HeldSet({}, {assigned_uri(SOURCE.source_id, f"{REPO}#2"): (1,)})

    async def clear():
        await app.unfollow(world.record, org="team", owner_uuid=OWNER, repo=REPO)

    # What lands after each page that deletes, as another job's command would.
    landing = [hold_issue_2, clear]
    deleted = store.delete_items

    async def delete_items(*args):
        await deleted(*args)
        await landing.pop(0)()

    monkeypatch.setattr(store, "delete_items", delete_items)
    retention = app.FeedRetention(SOURCE, CUTOFF, FLOOR)

    async def retire():
        return await app._retire(
            world.record, spec, "team", REPO, OWNER, TARGET, retention, resume_until=math.inf
        )

    # Issue 1 goes, the hold then keeps issue 2, issue 3 goes, and the cleared binding
    # stops the run before issue 4.
    assert await retire() == 2
    assert landing == []
    assert await _numbers(world.record, "feed_issues") == [2, 4]
    # A binding moved to another source of the repository ends a run of the first.
    world.sources["others"] = _source(
        "table", "33333333-2222-4333-8444-555555555555", name="others"
    )
    await _follow(world, name="others")
    assert await retire() == 0
    assert await _numbers(world.record, "feed_issues") == [2, 4]
    assert [fields["subject"]["items"] for _, fields in world.audits] == [1, 1]


@needs_clickhouse
@pytest.mark.asyncio
@pytest.mark.parametrize("retention_days", [400, 0])
async def test_a_retention_lengthened_or_cleared_during_a_run_ends_it(
    world, monkeypatch, retention_days
):
    """A change that deletes nothing is in force at once: a page after it reads the
    controls again and ends the run, rather than delete what the source now keeps."""
    monkeypatch.setattr(app, "DOCUMENT_BATCH", 1)
    issues = [_issue(n, updated_at=(OLD + timedelta(hours=n)).isoformat()) for n in (1, 2)]
    await world.record.insert("feed_issues", [row | IDENTITY for row in issues])
    await _follow(world)
    world.held = EMPTY
    deleted = store.delete_items

    async def delete_items(*args):
        await deleted(*args)
        world.controls = replace(CONTROLS, retention_days=retention_days)

    monkeypatch.setattr(store, "delete_items", delete_items)
    retention = app.FeedRetention(SOURCE, CUTOFF, FLOOR)

    async def retire():
        return await app._retire(
            world.record,
            app._PROVIDERS["github"],
            "team",
            REPO,
            OWNER,
            TARGET,
            retention,
            resume_until=math.inf,
        )

    assert await retire() == 1
    assert await _numbers(world.record, "feed_issues") == [2]
    # Controls that cannot be read then refuse the next run's first page.
    world.controls = ControlsUnreadable("a column is missing")
    with pytest.raises(domain.FeedInputError, match="retention could not be read"):
        await retire()
    assert await _numbers(world.record, "feed_issues") == [2]


@needs_clickhouse
@pytest.mark.asyncio
async def test_an_unbound_record_keeps_its_history_and_scans_from_its_cursors(world):
    await _seed(world.record)
    await _follow(world)
    followed, (written,) = await _bindings(world.record)
    assert followed == [BOUND]
    cleared = await app.unfollow(world.record, org="team", owner_uuid=OWNER, repo=REPO)
    assert cleared == {"repository": REPO, "follows": None}
    # Cleared under a later version, naming the source it followed.
    rows, (version,) = await _bindings(world.record)
    assert rows == [BOUND | {"deleted": 1}] and version > written
    assert await store.retention_binding(world.record, "team", REPO) is None
    world.sources = {}  # nothing is read in the deployment
    assert await _sync(world, deletes=False) == dict(items=0, comments=0, review_comments=0)
    assert world.since == dict.fromkeys(STREAMS)
    assert await _numbers(world.record, "feed_issues") == [1, 2, 4]
    assert await _numbers(world.record, "feed_prs") == [3]
    assert world.events == [] and world.audits == []
    # Following again reads as the last write.
    world.sources = {SOURCE.name: SOURCE}
    await _follow(world)
    rows, (again,) = await _bindings(world.record)
    assert rows == [BOUND] and again > version
    assert await store.retention_binding(world.record, "team", REPO) == {
        "source_namespace": "docs",
        "source_name": "records",
        "source_id": SOURCE.source_id,
    }


@needs_clickhouse
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal,changes",
    [
        ("could not be read", dict(controls=ControlsUnreadable("a column is missing"))),
        ("could not be read", dict(held=HoldsUnreadable("TimeoutError"))),
        ("gone or no longer a table source", dict(sources={})),
        (
            "gone or no longer a table source",
            dict(sources={"records": _source(source_id="3" * 8 + SOURCE.source_id[8:])}),
        ),
        ("gone or no longer a table source", dict(sources={"records": _source(reader="pages")})),
        # The source now reads another repository's container.
        ("gone or no longer a table source", dict(sources={"records": _source(item=OTHER)})),
    ],
)
async def test_a_retention_that_cannot_be_applied_refuses_the_run_before_any_request(
    world, refusal, changes
):
    await _seed(world.record)
    await _follow(world)
    before = await _versions(world.record)
    for name, value in changes.items():
        setattr(world, name, value)
    with pytest.raises(domain.FeedInputError, match=refusal):
        await _sync(world)
    world.metadata.assert_not_awaited()
    assert world.since == {} and world.events == []
    assert await _versions(world.record) == before


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_record_server_older_than_the_decision_settings_is_refused(world, monkeypatch):
    """`follow`, and a bound run before its first request, name the release they need,
    with nothing written; 25.3 is enough."""
    await _seed(world.record)
    await _follow(world)
    before = await _versions(world.record)
    refusal = "following a source needs ClickHouse 25.3 or later on the record"
    monkeypatch.setattr(store, "server_version", AsyncMock(return_value="25.2.4.1"))
    with pytest.raises(domain.FeedInputError, match=refusal):
        await _sync(world)
    with pytest.raises(domain.FeedInputError, match=refusal):
        await _follow(world)
    world.metadata.assert_not_awaited()
    assert world.since == {} and await _versions(world.record) == before
    monkeypatch.setattr(store, "server_version", AsyncMock(return_value="25.3.1.1"))
    assert (await _follow(world))["follows"] == "docs/records"


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_bound_record_whose_writer_cannot_delete_is_refused(world):
    await _follow(world)
    with pytest.raises(domain.FeedInputError, match="needs ALTER DELETE on the feed database"):
        await _sync(world, deletes=False)
    world.metadata.assert_not_awaited()
    with pytest.raises(domain.FeedInputError, match="needs ALTER DELETE on the feed database"):
        await _follow(world, deletes=False)


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_failed_audit_row_deletes_nothing(world):
    await _seed(world.record)
    before = await world.record.query_all(DOCUMENTS)
    await _follow(world)
    world.audit_error = OSError("audit store unreachable")
    world.held = EMPTY
    retention = app.FeedRetention(SOURCE, CUTOFF, FLOOR)
    with pytest.raises(OSError, match="audit store unreachable"):
        await app._retire(
            world.record,
            app._PROVIDERS["github"],
            "team",
            REPO,
            OWNER,
            TARGET,
            retention,
            resume_until=math.inf,
        )
    assert world.events == ["audit"]
    assert await _numbers(world.record, "feed_issues") == [1, 2, 4]
    assert await _numbers(world.record, "feed_prs") == [3]
    assert await world.record.query_all(DOCUMENTS) == before


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_page_whose_tombstones_did_not_land_deletes_nothing(world, monkeypatch):
    await _seed(world.record)
    before = await world.record.query_all(DOCUMENTS)
    await _follow(world)
    world.held = EMPTY

    async def lost(*args):
        world.events.append("tombstone_documents")

    monkeypatch.setattr(store, "tombstone_documents", lost)
    retention = app.FeedRetention(SOURCE, CUTOFF, FLOOR)
    with pytest.raises(domain.FeedInputError, match="was not tombstoned; retry the turn"):
        await app._retire(
            world.record,
            app._PROVIDERS["github"],
            "team",
            REPO,
            OWNER,
            TARGET,
            retention,
            resume_until=math.inf,
        )
    assert world.events == ["audit", "tombstone_documents"]
    assert await _numbers(world.record, "feed_issues") == [1, 2, 4]
    assert await _numbers(world.record, "feed_prs") == [3]
    assert await world.record.query_all(DOCUMENTS) == before


@needs_clickhouse
@pytest.mark.asyncio
async def test_follow_takes_only_a_table_source_of_the_feed_organization(world, monkeypatch):
    for changes in (
        dict(name="unknown"),
        dict(namespace="elsewhere"),  # another org's or namespace's source is not found
    ):
        with pytest.raises(domain.FeedInputError, match="must be a table source"):
            await _follow(world, **changes)
    world.sources = {"records": _source(reader="pages")}
    with pytest.raises(domain.FeedInputError, match="must be a table source"):
        await _follow(world)
    # A repository outside the allowlist or not configured, and a source of another
    # repository's container.
    with pytest.raises(domain.FeedInputError, match="allowlist"):
        await _follow(world, allowed_repos={OTHER})
    with pytest.raises(domain.FeedInputError, match="not configured"):
        await _follow(world, repo=OTHER)
    world.sources = {"records": _source(item=OTHER)}
    with pytest.raises(domain.FeedInputError, match="that reads the repository"):
        await _follow(world)
    assert await store.retention_binding(world.record, "team", REPO) is None
    # A record of an earlier version has no table for the binding until `init` runs.
    older = dict(org="team", owner_uuid=OWNER, schema_version=7)
    monkeypatch.setattr(store, "owner", AsyncMock(return_value=older))
    world.sources = {SOURCE.name: SOURCE}
    with pytest.raises(domain.FeedInputError, match="record predates retention; rerun init"):
        await _follow(world)
    cleared = await app.unfollow(world.record, org="team", owner_uuid=OWNER, repo=REPO)
    assert cleared == {"repository": REPO, "follows": None}


@needs_clickhouse
@pytest.mark.asyncio
async def test_an_item_is_as_recent_as_its_latest_comment_and_a_comment_alone_retires(world):
    """An issue past retention whose comment is recent stays, as its document's time is the
    comment's; a comment whose item the record does not hold is an item of its own, retired
    once it is past retention."""
    issues = [_issue(1, updated_at=OLD.isoformat()), _issue(2, updated_at=OLD.isoformat())]
    await world.record.insert("feed_issues", [row | IDENTITY for row in issues])
    comments = [
        _comment(10, OLD, "old reply"),
        _comment(20, NEW, "recent reply", number=2),
        _comment(30, OLD, "old reply on an issue not held", number=3),
        _comment(31, OLD, "and another", number=3),
        _comment(40, NEW, "recent reply on an issue not held", number=4),
    ]
    await world.record.insert("feed_comments", [row | IDENTITY for row in comments])
    await _follow(world)
    world.held = EMPTY
    retention = app.FeedRetention(SOURCE, CUTOFF, FLOOR)
    retired = await app._retire(
        world.record,
        app._PROVIDERS["github"],
        "team",
        REPO,
        OWNER,
        TARGET,
        retention,
        resume_until=math.inf,
    )
    assert retired == 2
    assert await _numbers(world.record, "feed_issues") == [2]
    assert await _numbers(world.record, "feed_comments", "comment_id") == [20, 40]
    assert [fields["subject"]["items"] for _, fields in world.audits] == [2]


@needs_clickhouse
@pytest.mark.asyncio
async def test_each_repository_follows_the_source_of_its_own_container(world):
    """Two sources each read one repository's container: each repository follows its own,
    its holds are read at its own source's copies, and its audit row names it."""
    others = _source(source_id="33333333-2222-4333-8444-555555555555", name="others", item=OTHER)
    world.sources["others"] = others
    world.metadata.side_effect = lambda repo, token: dict(id=7, full_name=repo, private=False)
    configured = await store.repository(world.record, "team", REPO)
    later = NOW + timedelta(seconds=2)
    other = configured | {"repository": OTHER, "revision": uuid.uuid4(), "version": later}
    await world.record.insert("feed_repositories", [other])
    identity = IDENTITY | {"repository": OTHER}
    stamp = OLD.isoformat()
    raw = [dict(number=n, title="Other", created_at=stamp, updated_at=stamp) for n in (1, 2)]
    issues = [domain.item_row(OTHER, data, is_pr=False) | {"is_private": 0} for data in raw]
    await world.record.insert("feed_issues", [row | identity for row in issues])
    await world.record.insert("feed_issues", [_issue(1, updated_at=stamp) | IDENTITY])
    spec = app._PROVIDERS["github"]
    for numbers, scope in (([1, 2], identity), ([1], IDENTITY)):
        await app._compose(
            world.record,
            spec,
            scope,
            numbers,
            private=False,
            observed=NOW,
            ignored=domain.Filters(),
        )
    # A source of one repository's container reads none of the other's documents.
    with pytest.raises(domain.FeedInputError, match="that reads the repository"):
        await _follow(world, repo=OTHER)
    assert (await _follow(world, repo=OTHER, name="others"))["follows"] == "docs/others"
    assert (await _follow(world))["follows"] == "docs/records"
    # A hold on the copy of the other repository's issue 1, at its own source's address,
    # and one at the address of the first source, where no copy of it lives.
    world.held = HeldSet(
        {},
        {
            assigned_uri(others.source_id, f"{OTHER}#1"): (1,),
            assigned_uri(SOURCE.source_id, f"{OTHER}#2"): (2,),
        },
    )
    assert (await _sync(world, repo=OTHER))["retired"] == 1
    stored = await world.record.query_all(
        "SELECT repository, number FROM feed_issues FINAL ORDER BY repository, number"
    )
    assert [(row["repository"], row["number"]) for row in stored] == [(OTHER, 1), (REPO, 1)]
    ((_, fields),) = world.audits
    assert fields["subject"] == {
        "source": "others",
        "repository": OTHER,
        "items": 1,
        "cutoff": "2024-01-03T00:00:00.000Z",
        "mechanism": "retention",
    }


@pytest.mark.asyncio
async def test_the_retirement_statements_bind_typed_parameters_and_name_no_body():
    ch = RecordingCH()
    ch.on("AS version", [{"version": "25.3.1.1"}])
    ch.on("DISTINCT stream", [{"stream": "items"}, {"stream": "review_comments"}])
    ch.on("AS found", [{"found": 1}])
    ch.on("FROM feed_issues FINAL", [])
    ch.on("AS now_ms", [{"now_ms": 2_000, "prior_ms": 1_000}])
    ch.on("FROM feed_documents FINAL", [{"number": "4", "item_id": f"{REPO}#4", "deleted": 0}])
    after = (OLD, 3)
    assert await store.server_version(ch) == "25.3.1.1"
    with pytest.raises(ValueError, match="record server version is unavailable"):
        await store.server_version(RecordingCH(strict=False))
    assert await store.stored_streams(ch, "team", REPO) == {"items", "review_comments"}
    assert await store.has_rows(ch, "team", REPO, CUTOFF)
    await store.expired_items(ch, "team", REPO, CUTOFF, after, 500)
    assert await store.document_items(ch, "team", REPO, [4, 5]) == {4: (f"{REPO}#4", False)}
    await store.tombstone_documents(ch, "team", REPO, [4])
    await store.delete_items(ch, "team", REPO, [4], [6])
    _version, held, found, listed, documents, _clock, tombstone, *deletes = ch.calls
    assert held.params == dict(org="team", repo=REPO) and "updated_at" not in held.sql
    assert found.params == dict(org="team", repo=REPO, before=CUTOFF)
    assert "{before:DateTime64(3, 'UTC')}" in found.sql
    assert listed.params == dict(org="team", repo=REPO, cutoff=CUTOFF, at=OLD, number=3, limit=500)
    # The reads name no body; the callers run them as decision reads.
    for read in (held, found, listed, documents):
        assert "body" not in read.sql and "condition_cache" not in read.sql
    # The checks merge nothing and stop at a row of each table, and of each comment kind.
    for read, tables in ((held, 4), (found, 3)):
        assert "FINAL" not in read.sql and read.sql.count("LIMIT 1") == tables
    assert "{cutoff:DateTime64(3, 'UTC')}" in listed.sql
    assert "{number:UInt64}" in listed.sql
    # An item's time takes in its comments.
    assert "FROM feed_comments FINAL" in listed.sql and "GROUP BY number" in listed.sql
    # The tombstone names every document column in its declared order, then the version.
    columns = ", ".join(f"`{column}`" for column in store.DOCUMENT_COLUMNS)
    assert tombstone.sql.startswith(f"INSERT INTO feed_documents ({columns}, version) SELECT ")
    assert tombstone.params == dict(
        org="team",
        repo=REPO,
        numbers=[4],
        empty=hashlib.sha256(b"").hexdigest(),
        version=2_000,
    )
    assert [(d.sql.split(" WHERE")[0], d.params["numbers"]) for d in deletes] == [
        ("DELETE FROM feed_documents", [4]),
        ("DELETE FROM feed_comments", [4, 6]),
        ("DELETE FROM feed_issues", [4]),
        ("DELETE FROM feed_prs", [6]),
    ]
    # The tombstone, written with `deleted = 1`, is left.
    assert deletes[0].sql.endswith("AND deleted = 0")
    # An empty page writes nothing.
    empty = RecordingCH()
    await store.tombstone_documents(empty, "team", REPO, [])
    await store.delete_items(empty, "team", REPO, [], [])
    assert await store.document_items(empty, "team", REPO, []) == {}
    assert empty.calls == []


@pytest.mark.asyncio
async def test_stored_streams_reads_each_stream_where_its_fetch_writes(monkeypatch):
    """Every row a provider's fetch writes is in the table, and of the `review` value,
    that `store.STREAM_ROWS` names for its stream, and every entry there is written, so
    a stream whose rows the repository holds starts at the cut-off
    (`FeedRetention.floor_of`)."""
    pull = f"https://api.github.com/repos/{REPO}/pulls/3"
    github = {
        "items": [_raw(1, NEW), _raw(3, NEW) | {"pull_request": {"url": pull}}],
        "comments": [_raw_comment(10, 1, NEW)],
        "review_comments": [_raw_comment(30, 3, NEW) | {"pull_request_url": pull}],
    }
    parent = {"number": 6, "team": {"id": TEAM_ID}}
    reply = dict(
        id="7b0e5a52-6c2f-4f0e-9a51-3d7c2f9e1b20",
        issue=parent,
        createdAt=NEW.isoformat(),
        updatedAt=NEW.isoformat(),
    )
    linear = {"items": [_linear_issue(6, NEW)], "comments": [reply]}

    async def github_pages(repo, token, stream, since, *, max_pages):
        return app.provider.Batch(github[stream], True)

    async def pull_request(repo, token, number):
        return next(item for item in github["items"] if item["number"] == number)

    async def linear_pages(api_key, stream, team_id, since, until, *, max_pages):
        return app.provider.Batch(linear[stream], True)

    monkeypatch.setattr(app.provider, "pages", github_pages)
    monkeypatch.setattr(app.provider, "pull_request", pull_request)
    monkeypatch.setattr(app.linear_feed.client, "pages", linear_pages)
    written = set()
    for name, repo in (("github", REPO), ("linear", TEAM)):
        spec = app._PROVIDERS[name]
        for stream in spec.streams:
            row = dict(repository=repo, max_pages=10)
            scan = await spec.fetch(row, stream, None, "read-only-secret", TEAM_ID)
            written |= {
                (stream, table, record.get("review"))
                for table, records in scan.records.items()
                for record in records
            }
    assert written == {
        (stream, table, review)
        for stream, rows in store.STREAM_ROWS.items()
        for table, review in rows
    }

"""A native kind's keep-out holds on every path that writes an item, beside the listing of
changes that test_native_keep_out checks: a code-host issue read again after a wait and
listed again by a full re-sync, a tracker issue its comment stream reads again by id or a
full re-sync fetches, and a page store's page read again within its revision's minute or
by a full re-sync. Each leaves out the turns of the person an entry holds by user id, and
holds a version that writes one of the person's forms at an address the entry erased
whole, retiring any earlier copy. Over the same worlds as test_native_keep_out."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import httpx
import pytest

from server.erasure.domain import keep_out
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.kinds import linear as linear_kind
from server.settings import settings
from tests.unit import test_notion_source_sync as page_store
from tests.unit.clock_fake import ManualClock
from tests.unit.github_issues_fake import FakeGitHub
from tests.unit.linear_fake import ORG_ID, FakeTracker, uid
from tests.unit.test_knowledge_source_sync import ORG, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.test_knowledge_source_sync_github import _ask_full
from tests.unit.test_knowledge_source_sync_github import key as key  # the fixture
from tests.unit.test_linear_teams_turn import LATER, _team, _teams_source
from tests.unit.test_linear_teams_turn import clock as clock  # the fixture
from tests.unit.test_linear_teams_turn import tracker as tracker  # the fixture
from tests.unit.test_native_keep_out import (
    ANA,
    BO,
    KEPT_OUT,
    REPO,
    URI,
    _blocks,
    _by,
    _entry,
    _keep_out,
    _sync,
    _written,
)
from tests.unit.test_native_keep_out import hub as hub  # the fixture
from tests.unit.test_native_keep_out import pages as pages  # the fixture
from tests.unit.test_notion_source_sync import PAGE, _page, _run, _Store, _uri

notion_world = page_store.world  # the page store world, which `pages` takes

FORM = "Write to ana@example.com for access."


def _forms() -> frozenset[str]:
    return keep_out.form_sha256(ORG, keep_out.Identifiers(emails=["ana@example.com"]), [])


def _upserted(world: _World) -> list[str]:
    return [inp.source_uri for inp, _ in world.upserts]


# --- A code-host issue -------------------------------------------------------------------


def _issue_answered(hub: FakeGitHub) -> None:
    """Issue 1, answered by Ben (user 502) and Cy (user 503)."""
    hub.issue(REPO, 1, updated=10)
    hub.comment(REPO, 1, body="Ben says the planner is fine.", login="ben", user_id=502)
    hub.comment(REPO, 1, body="Cy says it is not.", login="cy", user_id=503)


def test_a_code_host_issue_read_again_after_a_wait_leaves_out_the_kept_out_commenter(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_out(monkeypatch, _entry(uids=("github:id:502",)))
    _issue_answered(hub)
    # Its comments cannot be read, and the page is stuck at once, not asked again smaller
    # (`knowledge_page_retries` 0): the issue waits, and the next turn reads it again.
    monkeypatch.setattr(settings, "knowledge_page_retries", 0)
    hub.queue("/graphql", httpx.Response(502))
    _sync()
    assert world.upserts == []
    _sync()
    content = _written(world, URI)
    assert "Cy says it is not." in content and "Ben says" not in content


def test_a_code_host_full_re_sync_leaves_out_the_kept_out_commenter(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    _issue_answered(hub)
    _sync()
    assert "Ben says" in _written(world, URI)
    # The copy is lost: the full listing finds the issue without one and reads it after
    # the entry was recorded.
    world.docs.pop(URI)
    world.upserts.clear()
    _keep_out(monkeypatch, _entry(uids=("github:id:502",)))
    _ask_full(world)
    _sync()
    content = _written(world, URI)
    assert "Cy says it is not." in content and "Ben says" not in content


def test_a_code_host_version_read_again_after_a_wait_writing_the_person_s_form_is_held(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub.issue(REPO, 1, updated=10, body=FORM)
    _keep_out(monkeypatch, _entry(added=(URI,), forms=_forms()))
    # Its comments cannot be read, and the page is stuck at once, not asked again smaller
    # (`knowledge_page_retries` 0): the issue waits, and the next turn reads it again.
    monkeypatch.setattr(settings, "knowledge_page_retries", 0)
    hub.queue("/graphql", httpx.Response(502))
    _sync()
    assert world.upserts == []
    _sync()
    assert world.upserts == [] and URI not in world.docs


def test_a_code_host_version_a_full_re_sync_lists_writing_the_person_s_form_is_held(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub.issue(REPO, 1, updated=10, body="Nothing about anyone yet.")
    hub.issue(REPO, 2, updated=11, body="Nothing about anyone.")
    _sync()
    # The copy is lost: the full listing finds the issue without one.
    world.docs.pop(URI)
    world.upserts.clear()
    hub.issue(REPO, 1, updated=12, body=FORM)
    _keep_out(monkeypatch, _entry(added=(URI,), forms=_forms()))
    _ask_full(world)
    _sync()
    assert world.upserts == [] and URI not in world.docs


# --- A tracker issue ---------------------------------------------------------------------


def _tracker_issue(world: _World, tracker: FakeTracker) -> str:
    """A team source with one issue that commenters 1 (`KEPT_OUT`) and 2 answered."""
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.comment(1, 1, updated=11, body="Ben says the planner is fine.")
    tracker.comment(1, 2, updated=12, body="Cy says it is not.")
    world.sources = [_teams_source(_team(eng))]
    return linear_kind.address(ORG_ID, "issue", uid(1))


def _late_comment(tracker: FakeTracker, n: int, body: str) -> None:
    """A comment changed after the streams began, its issue's own time unmoved: the
    comment stream reads the issue again by id."""
    tracker.comment(1, n, updated=0, body=body)
    tracker.comments[uid(1)][-1]["updatedAt"] = LATER


def test_a_tracker_issue_its_comment_stream_reads_again_leaves_out_the_kept_out_commenter(
    world: _World, tracker: FakeTracker, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = _tracker_issue(world, tracker)
    _sync()
    assert "Ben says" in _written(world, uri)
    world.upserts.clear()
    _keep_out(monkeypatch, _entry(uids=(f"linear:{KEPT_OUT}",)))
    _late_comment(tracker, 3, "Dee agrees with Cy.")
    _sync()
    content = _written(world, uri)
    assert "Dee agrees with Cy." in content and "Cy says it is not." in content
    assert "Ben says" not in content


def test_a_tracker_version_writing_the_person_s_form_at_an_erased_address_is_held(
    world: _World, tracker: FakeTracker, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = _tracker_issue(world, tracker)
    _sync()
    world.upserts.clear()
    _keep_out(monkeypatch, _entry(added=(uri,), forms=_forms()))
    _late_comment(tracker, 3, FORM)
    _sync()
    # Held, and the earlier copy retired, so no earlier version reads as current.
    assert uri not in _upserted(world) and uri not in world.docs


def test_a_tracker_version_a_full_re_sync_reads_writing_the_person_s_form_is_held(
    world: _World, tracker: FakeTracker, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = _tracker_issue(world, tracker)
    tracker.comment(1, 3, updated=13, body=FORM)
    _sync()
    assert FORM in _written(world, uri)
    # The copy is lost, and the stream has nothing newer to read: the full listing finds
    # the issue without one and fetches it by id after the entry was recorded.
    world.docs.pop(uri)
    world.upserts.clear()
    _keep_out(monkeypatch, _entry(added=(uri,), forms=_forms()))
    asyncio.run(source_ops.request_full_sync(world.sources[0]))
    _sync()
    assert uri not in _upserted(world) and uri not in world.docs


# --- A page store's page -----------------------------------------------------------------


def _form_added(pages: _Store, monkeypatch: pytest.MonkeyPatch) -> str:
    """The page as one turn wrote it, then an entry that erased it whole and a block of
    Bo's writing one of the person's forms; its address."""
    _run()
    uri = _uri(pages, PAGE)
    assert pages.upserts == 1 and uri in pages.docs
    _keep_out(monkeypatch, _entry(added=(uri,), forms=_forms()))
    pages.blocks[PAGE] = [*pages.blocks[PAGE], _by(FORM, BO)]
    return uri


def test_a_page_version_read_again_within_its_minute_writing_the_person_s_form_is_held(
    pages: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _blocks(pages)
    # Read 30 s after its revision: the next turn reads it again.
    pages.now = datetime(2026, 1, 1, 0, 0, 30, tzinfo=UTC)
    uri = _form_added(pages, monkeypatch)
    pages.now = datetime(2026, 1, 1, 0, 1, tzinfo=UTC)
    _run()
    # Held, and the earlier copy retired, so no earlier version reads as current.
    assert pages.upserts == 1 and uri not in pages.docs


def test_a_page_version_a_full_re_sync_reads_writing_the_person_s_form_is_held(
    pages: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _blocks(pages)
    uri = _form_added(pages, monkeypatch)
    # The copy is lost: the full re-sync reads the page without one.
    pages.docs.pop(uri)
    _run(full=True)
    assert pages.upserts == 1 and uri not in pages.docs


def test_a_page_edited_again_leaves_out_the_kept_out_creator_s_new_block(
    pages: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An edit after the entry adds a block of the person's: the write leaves it out with
    their earlier ones, and keeps the others' blocks, the new ones among them."""
    _blocks(pages)
    _run()
    _keep_out(monkeypatch, _entry(uids=(f"notion:{BO}",)))
    pages.blocks[PAGE] = [
        *pages.blocks[PAGE],
        _by("Bo adds a cache note.", BO),
        _by("Ana adds a rollout note.", ANA),
    ]
    pages.pages[PAGE] = _page(PAGE, "2026-03-01T00:10:00.000Z", title="Design notes")
    pages.now = datetime(2026, 3, 1, 0, 20, tzinfo=UTC)
    _run()
    content = pages.docs[_uri(pages, PAGE)]["input"].content
    assert "Ana adds a rollout note." in content and "Ana plans the importer." in content
    assert "Bo adds" not in content and "Bo thinks" not in content

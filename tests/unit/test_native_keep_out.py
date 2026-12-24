"""A native kind's writes apply the namespace's keep-out: every participant of a composed
item is named by login and keyed by its upstream author id, the turn's writes go through
`native_write`, which drops the turns of a person an entry matches by either, and a
version the entry erased whole is held while it writes one of the person's forms. Over
the sync world of test_knowledge_source_sync, the GitHub fake and the tracker fake, and
for a page store, whose block creators are keyed by user id, the page store world of
test_notion_source_sync."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.erasure.app import speaker_entries
from server.erasure.domain import keep_out
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import person_hash
from server.knowledge.api.models_sources import KnowledgeSourceSyncNowInput
from server.knowledge.app import source_sync
from server.knowledge.app import sources as source_ops
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import discussion
from server.knowledge.domain.kinds import github
from server.knowledge.domain.kinds import linear as linear_kind
from server.knowledge.domain.kinds.issues import IgnoreLists, compose_issue
from tests.unit import test_notion_source_sync as page_store
from tests.unit.clock_fake import ManualClock
from tests.unit.github_issues_fake import FakeGitHub, at
from tests.unit.linear_fake import ORG_ID, FakeTracker, uid
from tests.unit.source_claims_fake import FakeLeases
from tests.unit.test_knowledge_source_sync import ORG, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.test_knowledge_source_sync_github import _github, _item, _listings
from tests.unit.test_knowledge_source_sync_github import key as key  # the fixture
from tests.unit.test_linear_teams_turn import _team, _teams_source
from tests.unit.test_linear_teams_turn import clock as clock  # the fixture
from tests.unit.test_linear_teams_turn import tracker as tracker  # the fixture
from tests.unit.test_notion_source_sync import (
    PAGE,
    _only_the_page,
    _page,
    _para,
    _run,
    _Store,
    _uri,
)

REPO = "acme/api"
URI = "github://acme/api/issues/1"


def _entry(
    *,
    names: tuple[str, ...] = (),
    uids: tuple[str, ...] = (),
    added: tuple[str, ...] = (),
    forms: Any = None,
) -> Any:
    return sm.SuppressionEntry(
        entry_id="sx_1",
        erasure_id="er_1",
        reference="",
        person=sm.HashedPerson(
            ORG,
            frozenset(),
            frozenset(),
            frozenset(person_hash(ORG, "name", n) for n in names),
            uids=frozenset(person_hash(ORG, "uid", u) for u in uids),
        ),
        retitle_later=False,
        retitled=frozenset(),
        selected={},
        kept_titles=frozenset(),
        decision_reach=None,
        include_naming_decisions=None,
        state="active",
        added=frozenset(address_sha256(a) for a in added),
        forms=forms or frozenset(),
    )


@pytest.fixture
def hub(world: _World, key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub(key[1]).install(monkeypatch)
    fake.repo(REPO)
    world.sources = [_github(key[0], items=[_item(REPO)])]
    return fake


def _keep_out(monkeypatch: pytest.MonkeyPatch, entry: Any) -> None:
    async def entries(org: str, namespace: str) -> tuple[Any, ...]:
        return (entry,)

    async def ids(org: str, namespace: str) -> frozenset[str]:
        return frozenset({entry.entry_id})

    async def erased(org: str, namespace: str, address: str) -> tuple[Any, ...]:
        return (entry,) if address in entry.added else ()

    monkeypatch.setattr(speaker_entries, "active_entries", entries)
    monkeypatch.setattr(speaker_entries, "entry_ids", ids)
    monkeypatch.setattr(speaker_entries, "erased_whole_at", erased)


def _sync() -> None:
    asyncio.run(source_sync.run_sync())


def _sync_now_full(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A person's `knowledge.source.sync_now` with `full` on the world's source."""

    async def _no_marker(src: Any, state: Any) -> str:
        return ""

    async def _namespace(org: str, namespace: str) -> None:
        return None

    monkeypatch.setattr(source_ops, "start_soon", _no_marker)
    monkeypatch.setattr(source_ops, "_require_source_namespace", _namespace)
    src = world.sources[0]
    body = KnowledgeSourceSyncNowInput(
        org=src.org, namespace=src.namespace, name=src.name, full=True
    )
    asyncio.run(source_ops.handle_knowledge_source_sync_now(body))


def test_every_participant_is_keyed_by_its_upstream_user_id() -> None:
    assert "github" in discussion.UID_KINDS
    entry = {
        "number": 1,
        "title": "t",
        "user": {"login": "ana", "id": 501},
        "body": "b",
        "created_at": at(0),
        "updated_at": at(1),
    }
    comment = {"author": {"login": "ben", "databaseId": 502}, "body": "c", "createdAt": at(1)}
    record = github.record_of(entry, [comment], REPO)
    composed = compose_issue(record, IgnoreLists(), store_kind="github")
    assert composed is not None
    assert [(p.store_id, p.store_kind) for p in composed.participants] == [
        ("id:501", "github"),
        ("id:502", "github"),
    ]
    keys = composed.turn_map(topic="t", item_time=composed.turns[0].said_at or record.opened_at)
    assert {"uid:github:id:501", "uid:github:id:502"} <= set(keys.speaker_keys())


# An entry names the person by the login given as a name, as a person erasure writes it,
# or holds their user id.
@pytest.mark.parametrize(
    "person", [{"names": ("ben",)}, {"uids": ("github:id:502",)}], ids=["login", "user_id"]
)
def test_a_kept_out_commenter_s_turns_are_left_out_of_every_write(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch, person: dict[str, Any]
) -> None:
    _keep_out(monkeypatch, _entry(**person))
    hub.issue(REPO, 1, updated=10)
    hub.comment(REPO, 1, body="Ben says the planner is fine.", login="ben", user_id=502)
    hub.comment(REPO, 1, body="Cy says it is not.", login="cy", user_id=503)
    _sync()
    [(inp, _)] = world.upserts
    assert "Cy says it is not." in inp.content
    assert "Ben says" not in inp.content
    # A reply by another author writes the issue again, still without them.
    world.upserts.clear()
    hub.comment(REPO, 1, body="Dee agrees with Cy.", login="dee", user_id=504, minute=20)
    hub.issue(REPO, 1, updated=30)
    _sync()
    [(inp, _)] = world.upserts
    assert "Dee agrees" in inp.content and "Ben says" not in inp.content


def test_a_kept_out_issue_author_leaves_no_author_stamp_or_tag(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_out(monkeypatch, _entry(uids=("github:id:501",)))
    hub.issue(REPO, 1, updated=10, body="Ana's own words.")
    hub.comment(REPO, 1, body="Cy says it is not.", login="cy", user_id=503)
    _sync()
    [(inp, _)] = world.upserts
    assert "Ana's own words." not in inp.content
    assert "source_author" not in inp.metadata
    assert not any(t.startswith("author:") for t in inp.tags)


def test_a_login_of_digits_never_matches_the_user_whose_numeric_id_it_spells(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The login `502`, as the change history keys it, is another person than user 502.
    _keep_out(monkeypatch, _entry(uids=("github:502",)))
    hub.issue(REPO, 1, updated=10)
    hub.comment(REPO, 1, body="Ben says the planner is fine.", login="ben", user_id=502)
    _sync()
    [(inp, _)] = world.upserts
    assert "Ben says the planner is fine." in inp.content
    [ben] = [p for p in world.turn_maps[URI].participants if p.name == "ben"]
    nobody = sm.ClearPerson.of([], [], [])
    assert not nobody.with_uids(["github:502"]).has_uid(ben.store_kind, ben.store_id)
    assert nobody.with_uids(["github:id:502"]).has_uid(ben.store_kind, ben.store_id)
    # No text names an account by its user id, so none adds a form to search for.
    user_ids = ["github:id:502", f"linear:{KEPT_OUT}", f"notion:{BO}"]
    assert keep_out.forms_of(keep_out.Identifiers(upstream_ids=user_ids), []) == ()


def test_a_version_writing_the_person_s_form_at_an_erased_address_is_held(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    forms = keep_out.form_sha256(ORG, keep_out.Identifiers(emails=["ana@example.com"]), [])
    _keep_out(monkeypatch, _entry(added=(URI,), forms=forms))
    hub.issue(REPO, 1, updated=10, body="Write to ana@example.com for access.")
    hub.issue(REPO, 2, updated=11, body="Nothing about anyone.")
    _sync()
    assert [inp.source_uri for inp, _ in world.upserts] == ["github://acme/api/issues/2"]


def _listed_whole(
    world: _World, hub: FakeGitHub, key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The repository's next turn writes its older issues again by a whole listing, which
    its listing of changes, past them, does not name: a full sync asked for once their
    copies are lost, or a change of the item's ignore lists, which changes every issue's
    revision."""
    hub.requests.clear()
    world.upserts.clear()
    if how == "sync_now_full":
        world.docs.clear()
        _sync_now_full(world, monkeypatch)
    else:
        world.sources = [_github(key[0], items=[_item(REPO, ignore_labels=["wontfix"])])]


@pytest.mark.parametrize("how", ["sync_now_full", "ignore_lists_changed"])
def test_a_kept_out_commenter_is_left_out_of_the_whole_listing_s_writes(
    world: _World,
    hub: FakeGitHub,
    key: tuple[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    hub.issue(REPO, 1, updated=10)
    hub.comment(REPO, 1, body="Ben says the planner is fine.", login="ben", user_id=502)
    hub.comment(REPO, 1, body="Cy says it is not.", login="cy", user_id=503)
    hub.issue(REPO, 2, updated=40)  # the stamp moves past issue 1
    _sync()
    assert "Ben says" in world.docs[URI]["content"]
    _keep_out(monkeypatch, _entry(uids=("github:id:502",)))
    _listed_whole(world, hub, key, monkeypatch, how)
    _sync()
    assert "" in _listings(hub, REPO)
    [content] = [inp.content for inp, _ in world.upserts if inp.source_uri == URI]
    assert "Cy says it is not." in content and "Ben says" not in content


@pytest.mark.parametrize("how", ["sync_now_full", "ignore_lists_changed"])
def test_a_whole_listing_holds_a_version_writing_the_person_s_form_at_an_erased_address(
    world: _World,
    hub: FakeGitHub,
    key: tuple[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    hub.issue(REPO, 1, updated=10, body="Write to ana@example.com for access.")
    hub.issue(REPO, 2, updated=40, body="Nothing about anyone.")
    _sync()
    assert URI in world.docs
    forms = keep_out.form_sha256(ORG, keep_out.Identifiers(emails=["ana@example.com"]), [])
    _keep_out(monkeypatch, _entry(added=(URI,), forms=forms))
    _listed_whole(world, hub, key, monkeypatch, how)
    _sync()
    assert "" in _listings(hub, REPO)
    assert [inp.source_uri for inp, _ in world.upserts] == ["github://acme/api/issues/2"]


# The tracker's commenter 1 and 2 (`FakeTracker.comment`), keyed by their user ids.
KEPT_OUT, OTHER = uid(601), uid(602)


def _tracker_issue(world: _World, tracker: FakeTracker) -> str:
    """A team source with one issue that commenters 1 and 2 answered; its address."""
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.comment(1, 1, updated=11, body="Ben says the planner is fine.")
    tracker.comment(1, 2, updated=12, body="Cy says it is not.")
    world.sources = [_teams_source(_team(eng))]
    return linear_kind.address(ORG_ID, "issue", uid(1))


def _written(world: _World, uri: str) -> str:
    [content] = [inp.content for inp, _ in world.upserts if inp.source_uri == uri]
    return content


def test_every_tracker_participant_is_keyed_by_its_user_id(
    world: _World, tracker: FakeTracker
) -> None:
    assert "linear" in discussion.UID_KINDS
    uri = _tracker_issue(world, tracker)
    _sync()
    keys = set(world.turn_maps[uri].speaker_keys())
    assert {f"uid:linear:{uid(501)}", f"uid:linear:{KEPT_OUT}", f"uid:linear:{OTHER}"} <= keys


def test_a_kept_out_tracker_commenter_is_left_out_of_the_stream_s_write(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_out(monkeypatch, _entry(uids=(f"linear:{KEPT_OUT}",)))
    uri = _tracker_issue(world, tracker)
    _sync()
    content = _written(world, uri)
    assert "Cy says it is not." in content and "Ben says" not in content


@pytest.mark.parametrize("request_full", ["full_sync_request", "sync_now_full"])
def test_a_kept_out_tracker_commenter_is_left_out_of_the_full_listing_s_fetch(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch, request_full: str
) -> None:
    uri = _tracker_issue(world, tracker)
    _sync()
    assert "Ben says" in world.docs[uri]["content"]
    # The copy is lost, and the stream has nothing newer to read: the full listing finds
    # the listed issue without a copy and fetches it by id after the entry was recorded.
    world.docs.pop(uri)
    world.upserts.clear()
    _keep_out(monkeypatch, _entry(uids=(f"linear:{KEPT_OUT}",)))
    if request_full == "full_sync_request":
        asyncio.run(source_ops.request_full_sync(world.sources[0]))
    else:
        _sync_now_full(world, monkeypatch)
    _sync()
    content = _written(world, uri)
    assert "Cy says it is not." in content and "Ben says" not in content


def test_a_kept_out_tracker_commenter_is_left_out_of_the_comment_reconcile_s_write(
    world: _World, tracker: FakeTracker, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = _tracker_issue(world, tracker)
    tracker.comment(1, 3, updated=13, body="Deleted later.")
    _sync()
    assert "Ben says" in world.docs[uri]["content"]
    # A deleted comment moves nothing: the team's reconcile fetches the issue again.
    del tracker.comments[uid(1)][2]
    _keep_out(monkeypatch, _entry(uids=(f"linear:{KEPT_OUT}",)))
    clock.t += timedelta(days=8).total_seconds()
    world.upserts.clear()
    _sync()
    content = _written(world, uri)
    assert "Cy says it is not." in content
    assert "Ben says" not in content and "Deleted later." not in content


def test_a_project_update_writing_the_person_s_form_at_an_erased_address_is_held(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.node("project_updates", 1, updated=10, body="Write to ana@example.com for access.")
    tracker.node("project_updates", 2, updated=11, body="Nothing about anyone.")
    erased = linear_kind.address(ORG_ID, "project-update", uid(8001))
    forms = keep_out.form_sha256(ORG, keep_out.Identifiers(emails=["ana@example.com"]), [])
    _keep_out(monkeypatch, _entry(added=(erased,), forms=forms))
    world.sources = [_teams_source(_team(eng, include=["project_updates"]))]
    _sync()
    assert [inp.source_uri for inp, _ in world.upserts] == [
        linear_kind.address(ORG_ID, "project-update", uid(8002))
    ]


# A page store's block creators.
ANA, BO = "a0000001-aaaa-4aaa-8aaa-000000000001", "b0000002-bbbb-4bbb-8bbb-000000000002"
# The page store world of test_notion_source_sync, as the fixture `notion_world`: this
# module's `world` is the sync world of test_knowledge_source_sync.
notion_world = page_store.world


@pytest.fixture
def pages(notion_world: _Store, monkeypatch: pytest.MonkeyPatch) -> _Store:
    """The page store world of test_notion_source_sync, its writes under in-memory source
    claims."""
    FakeLeases.install(monkeypatch)
    return notion_world


def _by(text: str, who: str) -> dict[str, Any]:
    user = {"object": "user", "id": who}
    return _para(text, id=f"{who[:8]}-{len(text):04d}", created_by=user, last_edited_by=user)


def _blocks(pages: _Store) -> None:
    """The page: Ana's two paragraphs around one of Bo's."""
    _only_the_page(pages)
    pages.blocks[PAGE] = [
        _by("Ana plans the importer.", ANA),
        _by("Bo thinks the cache is stale.", BO),
        _by("Ana ships it on Friday.", ANA),
    ]


def test_every_block_creator_is_keyed_by_their_user_id(pages: _Store) -> None:
    assert "notion" in discussion.UID_KINDS
    _blocks(pages)
    _run()
    doc = pages.docs[_uri(pages, PAGE)]
    turn_map = doc["turn_map"]
    assert [(p.store_id, p.store_kind) for p in turn_map.participants] == [
        # The page's creator first: the fixture's page names none.
        (ANA, "notion"),
        (BO, "notion"),
    ]
    assert {f"uid:notion:{ANA}", f"uid:notion:{BO}"} <= set(turn_map.speaker_keys())
    # No user id reaches the document's metadata or tags.
    assert ANA not in str(doc["metadata"]) and ANA not in str(doc["tags"])


@pytest.mark.parametrize("path", ["incremental", "unsettled", "full"])
def test_a_kept_out_block_creator_is_left_out_of_every_page_write(
    pages: _Store, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    _blocks(pages)
    if path == "unsettled":
        # Read 30 s after its revision: the next turn reads it again.
        pages.now = datetime(2026, 1, 1, 0, 0, 30, tzinfo=UTC)
    _run()
    assert "Bo thinks" in pages.docs[_uri(pages, PAGE)]["input"].content
    # An entry holds the person's user id, as a person erasure of a page store writes it.
    _keep_out(monkeypatch, _entry(uids=(f"notion:{BO}",)))
    if path == "incremental":
        pages.pages[PAGE] = _page(PAGE, "2026-03-01T00:10:00.000Z", title="Design notes")
        pages.now = datetime(2026, 3, 1, 0, 20, tzinfo=UTC)
        _run()
    elif path == "unsettled":
        pages.now = datetime(2026, 1, 1, 0, 1, tzinfo=UTC)
        _run()
    else:
        # The copy is lost: the full listing finds the page without one and reads it.
        pages.docs.pop(_uri(pages, PAGE))
        _run(full=True)
    assert pages.upserts == 2
    doc = pages.docs[_uri(pages, PAGE)]
    content = doc["input"].content
    assert "Ana plans the importer." in content and "Ana ships it on Friday." in content
    assert "Bo thinks" not in content
    assert f"uid:notion:{BO}" not in doc["turn_map"].speaker_keys()


def test_a_page_writing_the_person_s_form_at_an_erased_address_is_held(
    pages: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _only_the_page(pages)
    pages.blocks[PAGE] = [_by("Write to bo@example.com for access.", ANA)]
    forms = keep_out.form_sha256(ORG, keep_out.Identifiers(emails=["bo@example.com"]), [])
    _keep_out(monkeypatch, _entry(added=(_uri(pages, PAGE),), forms=forms))
    _run()
    assert pages.upserts == 0 and _uri(pages, PAGE) not in pages.docs

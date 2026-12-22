"""A native kind's writes apply the namespace's keep-out: every participant of a composed
item is named by login and keyed by its upstream author id, the turn's writes go through
`native_write`, which drops the turns of a person an entry matches by either, and a
version the entry erased whole is held while it writes one of the person's forms. Over
the sync world of test_knowledge_source_sync and the GitHub fake."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.erasure.app import speaker_entries
from server.erasure.domain import keep_out
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import person_hash
from server.knowledge.app import source_sync
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import discussion
from server.knowledge.domain.kinds import github
from server.knowledge.domain.kinds.issues import IgnoreLists, compose_issue
from tests.unit.github_issues_fake import FakeGitHub, at
from tests.unit.test_knowledge_source_sync import ORG, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.test_knowledge_source_sync_github import _github, _item
from tests.unit.test_knowledge_source_sync_github import key as key  # the fixture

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
    # No text names an account by its numeric id, so it adds no form to search for.
    assert keep_out.forms_of(keep_out.Identifiers(upstream_ids=["github:id:502"]), []) == ()


def test_a_version_writing_the_person_s_form_at_an_erased_address_is_held(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    forms = keep_out.form_sha256(ORG, keep_out.Identifiers(emails=["ana@example.com"]), [])
    _keep_out(monkeypatch, _entry(added=(URI,), forms=forms))
    hub.issue(REPO, 1, updated=10, body="Write to ana@example.com for access.")
    hub.issue(REPO, 2, updated=11, body="Nothing about anyone.")
    _sync()
    assert [inp.source_uri for inp, _ in world.upserts] == ["github://acme/api/issues/2"]

"""The sync turn of a `github` source (server/knowledge/app/source_sync_github.py) over the
in-memory registry and document store of test_knowledge_source_sync and the GitHub API of
`tests.unit.github_issues_fake`: what a turn lists, fetches and writes, where each
repository's listing resumes, and what it records of each repository. Every repository,
issue and comment is made up here."""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import timedelta
from typing import Any

import httpx
import pytest

from server.core.datetimes import parse_iso_aware
from server.core.secrets_at_rest import seal
from server.knowledge.app import source_sync
from server.knowledge.domain import failures, kinds
from server.knowledge.domain.kinds import github
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.settings import settings
from tests.unit.github_issues_fake import INSTALLATION, FakeGitHub, at, credential, pem
from tests.unit.test_knowledge_source_sync import _detail, _source, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.upstream_budget_fake import FakeBudgets

API, WEB = "acme/api", "acme/web"


def _item(full_name: str, **kw: Any) -> dict[str, Any]:
    owner, name = full_name.split("/")
    return {"type": "repository", "id": full_name, "owner": owner, "name": name, **kw}


@pytest.fixture(scope="module")
def key() -> tuple[str, Any]:
    return pem()


def _github(key: str, **kw: Any) -> KnowledgeSource:
    fields = {
        "kind": "github",
        "config": {},
        "items": [_item(API), _item(WEB)],
        "credential_enc": seal("knowledge_sources.credential", credential(key)),
        **kw,
    }
    return dataclasses.replace(_source(), **fields)


@pytest.fixture
def hub(world: _World, key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub(key[1]).install(monkeypatch)
    fake.repo(API)
    fake.repo(WEB)
    world.sources = [_github(key[0])]
    return fake


def _sync(**kw: Any) -> source_sync.PassResult:
    return asyncio.run(source_sync.run_sync(**kw))


def _repositories(world: _World) -> dict[str, Any]:
    return _detail(world)["github_repositories"]


def _upserted(world: _World) -> dict[str, Any]:
    return {inp.source_uri: inp for inp, _ in world.upserts}


def test_a_turn_writes_every_issue_of_each_repository_and_no_pull_request(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(API, 1, updated=10, created=5, labels=("bug",), state="closed")
    hub.comment(API, 1, body="Seen on the main branch too.", minute=7)
    hub.issue(API, 2, updated=11, pull_request=True)
    hub.issue(WEB, 3, updated=12, login="dependabot[bot]", user_id=900)
    result = _sync()
    assert result.changed == 2 and result.failed == 0
    written = _upserted(world)
    assert set(written) == {"github://acme/api/issues/1", "github://acme/web/issues/3"}
    inp = written["github://acme/api/issues/1"]
    assert world.upserts[0][1] == SYNC_WORKER_ACTOR and inp.source_class == "imported"
    assert inp.title == "#1 Issue 1"
    assert inp.source_link == "https://github.com/acme/api/issues/1"
    assert "Seen on the main branch too." in inp.content
    # The base tags, the issue's own and the managed ones (author, creation month, repo).
    assert inp.tags == [
        "source-kind:design_doc",
        "source:decks",
        "repository:acme/api",
        "state:closed",
        "label:bug",
        "author:ana",
        "created:2026-01",
        "repo:abc",
    ]
    meta = inp.metadata
    assert meta["source_kind"] == "github" and meta["ingested_from"] == "acme/api#1"
    assert meta["source_revision"] == at(10) and meta["ingested_format"] == "markdown"
    assert meta["source_created_at"] == "2026-01-01T00:05:00+00:00"
    assert (meta["source_author"], meta["source_item_type"]) == ("ana", "issue_thread")
    assert meta["source_status"] == "current"
    # Each author is keyed by user id, the key a keep-out entry may hold.
    turn_map = world.turn_maps["github://acme/api/issues/1"]
    assert {"uid:github:id:501", "uid:github:id:502"} <= set(turn_map.speaker_keys())
    states = _repositories(world)
    assert states[API]["status"] == "ok" and states[API]["documents"] == 1
    assert states[WEB]["documents"] == 1 and states[API]["repo_id"] == 1000


def test_a_changed_issue_is_written_again_and_an_unchanged_one_is_not_fetched(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(API, 1, updated=10)
    hub.comment(API, 1, body="First.")
    hub.issue(API, 2, updated=11)
    hub.comment(API, 2, body="Second.")
    _sync()
    hub.requests.clear()
    world.upserts.clear()
    hub.comment(API, 2, body="Third.")
    hub.issue(API, 2, updated=20)
    result = _sync()
    assert result.changed == 1
    assert list(_upserted(world)) == ["github://acme/api/issues/2"]
    assert "Third." in world.upserts[0][0].content
    # The listing starts from the stamp, a minute before the last change it saw.
    listing = next(r for r in hub.requests if r.url.path == f"/repos/{API}/issues")
    assert listing.url.params["since"] == "2026-01-01T00:10:00.000Z"
    assert hub.graphql_numbers() == [2]


def test_an_issue_without_comments_sends_no_comment_query(
    world: _World, hub: FakeGitHub, upstream_budgets: FakeBudgets
) -> None:
    hub.issue(API, 1, updated=10)
    _sync()
    assert "github://acme/api/issues/1" in _upserted(world)
    assert hub.graphql_numbers() == []
    assert not [k for k in upstream_budgets.rows if k.method_class == "graphql"]


def test_the_stamp_follows_each_whole_page_and_a_cut_turn_resumes_from_it(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    for n in range(1, 1051):
        hub.issue(API, n, updated=n)
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 400)
    _sync()
    assert len(world.upserts) == 400
    # Each page after the first starts again at the issue the page before ended on, so
    # four pages name 397 issues; the fifth met the pass bound: the stamp is the fourth's.
    assert _listings(hub, API)[:3] == ["", "2026-01-01T01:39:59.000Z", "2026-01-01T03:18:59.000Z"]
    state = _repositories(world)[API]
    assert state["stamp"] == "2026-01-01T06:36:00.000Z"  # at(397) less a minute
    assert "listed_at" not in state
    started = state["first_listing_at"]
    hub.requests.clear()
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 2000)
    _sync()
    assert len(world.upserts) == 1050
    # The first listing resumed and ended: a full one from its first turn's start, so
    # no listing from the first page follows it.
    listings = _listings(hub, API)
    assert listings[0] == "2026-01-01T06:36:00.000Z" and "" not in listings
    state = _repositories(world)[API]
    newest = parse_iso_aware(at(1050))
    assert newest is not None
    assert state["stamp"] == source_sync.stamp_of(newest - timedelta(seconds=60))
    assert state["status"] == "ok" and state["documents"] == 1050
    assert state["full_listed_at"] == started and "first_listing_at" not in state


def test_author_tags_follow_the_option_and_the_author_is_stamped_either_way(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(API, 1, updated=10)
    _sync()
    assert "author:ana" in world.upserts[0][0].tags
    world.upserts.clear()
    off = {kinds.AUTHOR_TAGS.key: False}
    world.sources = [dataclasses.replace(world.sources[0], kind_options=off)]
    hub.issue(API, 1, updated=30)
    _sync()
    [(inp, _)] = world.upserts
    assert not any(t.startswith("author:") for t in inp.tags)
    assert inp.metadata["source_author"] == "ana"
    assert "repository:acme/api" in inp.tags


def test_a_repository_s_listing_time_moves_on_a_turn_that_changes_nothing(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(API, 1, updated=10)
    _sync()
    first = _repositories(world)[API]["listed_at"]
    _sync()
    second = _repositories(world)[API]["listed_at"]
    assert second > first
    found = github.synced_at(_detail(world), github.address(API, 1))
    assert found is not None and found.isoformat() == second


def test_a_private_repository_is_read_only_once_attested(world: _World, hub: FakeGitHub) -> None:
    hub.repo("acme/secret", private=True)
    hub.issue("acme/secret", 1, updated=10)
    hub.issue(API, 2, updated=10)
    src = world.sources[0]
    world.sources = [dataclasses.replace(src, items=[*src.items, _item("acme/secret")])]
    _sync()
    assert set(_upserted(world)) == {"github://acme/api/issues/2"}
    state = _repositories(world)["acme/secret"]
    assert "stamp" not in state
    assert (state["status"], state["status_reason"]) == ("no_access", "private_unattested")
    assert _detail(world)["error"] == "no_access: acme/secret"
    # An attestation covers the private repositories it was given for, by GitHub's id.
    other = _attested(hub, API)
    world.sources = [dataclasses.replace(world.sources[0], kind_options=other)]
    _sync()
    assert "github://acme/secret/issues/1" not in _upserted(world)
    assert _repositories(world)["acme/secret"]["status_reason"] == "private_unattested"
    world.sources = [
        dataclasses.replace(world.sources[0], kind_options=_attested(hub, "acme/secret"))
    ]
    _sync()
    assert "github://acme/secret/issues/1" in _upserted(world)
    assert _repositories(world)["acme/secret"]["status"] == "ok"


def _attested(hub: FakeGitHub, *names: str) -> dict[str, Any]:
    """The kind options of a source whose attestation covers the repositories `names`."""
    covered = [(hub.repos[n].repo_id, n) for n in names]
    return {"private_repositories_attested": github.attestation({"at": at(0)}, covered)}


def test_an_attested_private_repository_a_cut_installation_list_misses_is_read(
    world: _World, hub: FakeGitHub
) -> None:
    hub.repo("acme/secret", private=True)
    hub.issue("acme/secret", 1, updated=10)
    attested = _attested(hub, "acme/secret")
    items = [_item(API), _item("acme/secret")]
    world.sources = [dataclasses.replace(world.sources[0], items=items, kind_options=attested)]
    # The installation's list stops at its first page: GitHub is asked of each repository.
    hub.queue("/installation/repositories", httpx.Response(502))
    _sync()
    assert "github://acme/secret/issues/1" in _upserted(world)
    assert _repositories(world)["acme/secret"]["status"] == "ok"
    assert "/repos/acme/secret" in hub.paths()


def test_a_public_repository_outside_the_installation_is_read(
    world: _World, hub: FakeGitHub
) -> None:
    hub.repo("acme/open", installed=False)
    hub.issue("acme/open", 4, updated=10)
    hub.repo("acme/hidden", private=True, installed=False)
    src = world.sources[0]
    items = [*src.items, _item("acme/open"), _item("acme/hidden")]
    world.sources = [dataclasses.replace(src, items=items)]
    result = _sync()
    assert "github://acme/open/issues/4" in _upserted(world)
    # One the token cannot see is named, and fails the turn.
    states = _repositories(world)
    assert states["acme/open"]["status"] == "ok"
    assert (states["acme/hidden"]["status"], states["acme/hidden"]["status_reason"]) == (
        "no_access",
        "http_404",
    )
    assert result.failed == 1 and _detail(world)["error"] == "no_access: acme/hidden"


def test_a_repository_removed_from_the_items_keeps_its_entry(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(API, 1, updated=10)
    hub.issue(WEB, 2, updated=10)
    _sync()
    entry = _repositories(world)[WEB]
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    hub.requests.clear()
    _sync()
    # Its copies stay, under the name its entry keeps.
    assert _repositories(world)[WEB] == entry
    assert f"/repos/{WEB}/issues" not in hub.paths()


def test_a_repository_s_state_keeps_keys_this_build_does_not_write(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(API, 1, updated=10)
    _sync()
    detail = _detail(world)
    detail["github_repositories"][API]["later_key"] = {"kept": True}
    world.states["decks"]["detail"] = source_sync.json.dumps(detail)
    _sync()
    assert _repositories(world)[API]["later_key"] == {"kept": True}


def test_a_rate_limit_ends_the_turn_and_names_when_the_repository_reads_again(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(API, 1, updated=10)
    hub.queue(
        f"/repos/{API}/issues",
        httpx.Response(403, headers={"x-ratelimit-remaining": "0", "retry-after": "120"}),
    )
    _sync()
    detail = _detail(world)
    assert detail["status"] == "rate_limited"
    state = detail["github_repositories"][API]
    assert state["status"] == "rate_limited" and state["reset_at"]
    assert "stamp" not in state
    # Nothing more was asked of GitHub after the limit.
    assert hub.paths()[-1] == f"/repos/{API}/issues"
    assert world.upserts == []


def test_an_installation_that_could_write_fails_the_turn_naming_the_permission(
    world: _World, hub: FakeGitHub
) -> None:
    hub.permissions = {"issues": "write", "metadata": "read"}
    hub.issue(API, 1, updated=10)
    _sync()
    detail = _detail(world)
    assert detail["status"] == "credential_invalid"
    assert detail["error"] == "write permission: issues:write"
    assert world.upserts == []


def test_a_turn_s_failure_names_no_permission_or_level_of_another_shape(
    world: _World, hub: FakeGitHub
) -> None:
    hub.permissions = {"issues": "read", "metadata": "read", "<b>": "write", "contents": "w" * 40}
    _sync()
    named = "contents:unrecognised_level, unrecognised_permission"
    assert _detail(world)["error"] == "write permission: " + named


@pytest.mark.parametrize(
    "level",
    ["Write marker", "<b>marker</b>", "marker\nwrite", "marker" * 3, ["marker"], {"marker": 7}],
    ids=["upper_case_and_space", "markup", "line_break", "eighteen_letters", "list", "object"],
)
def test_a_turn_s_failure_holds_nothing_of_a_level_of_another_shape(
    world: _World, hub: FakeGitHub, level: Any
) -> None:
    """Fails when the source's sync state holds any of a level the installation's answer
    states in another shape."""
    hub.permissions = {"issues": "read", "metadata": "read", "contents": level}
    _sync()
    assert _detail(world)["error"] == "write permission: contents:unrecognised_level"
    assert "marker" not in world.states["decks"]["detail"]


def test_a_turn_s_failure_of_many_permissions_is_cut_as_a_client_error_is(
    world: _World, hub: FakeGitHub
) -> None:
    """Fails when the stored text grows with the number of permissions the answer names."""
    many = {f"perm_{chr(97 + i // 26)}{chr(97 + i % 26)}": "write" for i in range(40)}
    hub.permissions = {"issues": "read", "metadata": "read", **many}
    _sync()
    error = _detail(world)["error"]
    assert error.startswith("write permission: perm_aa:write, perm_ab:write") and len(error) == 200


@pytest.mark.parametrize("status", [403, 404])
def test_an_installation_github_refuses_fails_the_turn_as_a_credential_to_rotate(
    world: _World, hub: FakeGitHub, status: int
) -> None:
    # 404: no such installation of the App, or it was uninstalled; 403: it is suspended.
    path = f"/app/installations/{INSTALLATION}/access_tokens"
    hub.queue(path, httpx.Response(status, json={"message": "refused"}))
    hub.issue(API, 1, updated=10)
    _sync()
    detail = _detail(world)
    assert detail["status"] == "credential_invalid"
    assert detail["error"] == f"github installation: http_{status}"
    assert world.upserts == []


def test_a_credential_that_is_no_app_credential_fails_closed(
    world: _World, hub: FakeGitHub
) -> None:
    sealed = seal("knowledge_sources.credential", "not an app credential")
    world.sources = [dataclasses.replace(world.sources[0], credential_enc=sealed)]
    _sync()
    assert _detail(world)["status"] == "credential_invalid"
    assert hub.requests == []


def test_a_failed_listing_keeps_that_repository_s_stamp_and_reads_the_others(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(API, 1, updated=10)
    hub.issue(WEB, 2, updated=10)
    hub.queue(f"/repos/{API}/issues", httpx.Response(502))
    _sync()
    assert set(_upserted(world)) == {"github://acme/web/issues/2"}
    states = _repositories(world)
    assert "stamp" not in states[API] and states[WEB]["status"] == "ok"
    assert (states[API]["status"], states[API]["status_reason"]) == ("no_access", "http_502")
    assert _detail(world)["status"] == "failed"


def test_the_sync_block_shows_each_repository(world: _World, hub: FakeGitHub) -> None:
    from server.knowledge.domain import sources as domain

    hub.issue(API, 1, updated=10)
    _sync()
    shown = domain.sync_of(world.states["decks"]["detail"])["repositories"]
    assert [r["repository"] for r in shown] == [API, WEB]
    assert shown[0]["status"] == "ok" and shown[0]["documents"] == 1
    assert shown[0]["stamp"] == "2026-01-01T00:09:00.000Z"


def _listings(hub: FakeGitHub, full_name: str) -> list[str]:
    """The `since` of each page of the repository's issues asked by its name, '' for none:
    every page but one a next link names."""
    return [
        r.url.params.get("since", "")
        for r in hub.requests
        if r.url.path == f"/repos/{full_name}/issues"
    ]


def test_an_issue_that_waits_holds_the_stamp_below_it_over_every_later_page(
    world: _World, hub: FakeGitHub
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    hub.page_size = 2
    hub.issue(API, 1, updated=10)
    hub.comment(API, 1, body="Seen again.")
    for n in (2, 3, 4):
        hub.issue(API, n, updated=10 + n)
    # The first issue's comments cannot be read; the second page is clean.
    hub.queue("/graphql", httpx.Response(502))
    _sync()
    assert set(_upserted(world)) == {f"github://acme/api/issues/{n}" for n in (2, 3, 4)}
    state = _repositories(world)[API]
    assert state["stamp"] == "2026-01-01T00:09:00.000Z"  # at(10) less a minute
    # Read, though its listing did not reach its end.
    assert "listed_at" not in state and state["status"] == "ok"
    hub.requests.clear()
    world.upserts.clear()
    _sync()
    assert _listings(hub, API)[0] == "2026-01-01T00:09:00.000Z"
    assert list(_upserted(world)) == ["github://acme/api/issues/1"]
    state = _repositories(world)[API]
    assert state["status"] == "ok" and state["stamp"] == "2026-01-01T00:13:00.000Z"


@pytest.mark.parametrize(
    ("answer", "failed"),
    [
        (httpx.Response(503), ("no_access", "http_503")),
        (
            httpx.Response(403, headers={"x-ratelimit-remaining": "0", "retry-after": "120"}),
            ("rate_limited", ""),
        ),
    ],
)
def test_a_repository_read_again_is_ok_while_one_of_its_issues_waits(
    world: _World,
    hub: FakeGitHub,
    upstream_budgets: FakeBudgets,
    answer: httpx.Response,
    failed: tuple[str, str],
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    hub.issue(API, 1, updated=10)
    hub.comment(API, 1, body="Seen again.")
    hub.queue(f"/repos/{API}/issues", answer)
    _sync()
    state = _repositories(world)[API]
    assert (state["status"], state.get("status_reason", "")) == failed
    upstream_budgets.advance(600)  # past the rate limit's pause
    # The next turn reads it, though the issue's comments cannot be read yet.
    hub.queue("/graphql", httpx.Response(502))
    _sync()
    state = _repositories(world)[API]
    assert (state["status"], state["status_reason"], state["reset_at"]) == ("ok", "", "")
    assert "listed_at" not in state and world.upserts == []


def test_a_full_sync_request_lists_every_issue_once(world: _World, hub: FakeGitHub) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    hub.issue(API, 1, updated=10)
    _sync()
    # A listing from the start is a full one: the next turn lists changes alone.
    first = _repositories(world)[API]["full_listed_at"]
    hub.requests.clear()
    _sync()
    assert _listings(hub, API) == ["2026-01-01T00:09:00.000Z"]
    _ask_full(world)
    hub.requests.clear()
    _sync()
    assert _listings(hub, API) == ["2026-01-01T00:09:00.000Z", ""]
    state = _repositories(world)[API]
    assert state["full_listed_at"] > first and (state["phase"], state["full_since"]) == ("", "")
    hub.requests.clear()
    _sync()
    assert _listings(hub, API) == ["2026-01-01T00:09:00.000Z"]


def _ask_full(world: _World) -> None:
    """A person's full sync request, made now."""
    from server.core.datetimes import utc_now

    detail = _detail(world)
    detail |= {"full": True, "requested_at": utc_now().isoformat(timespec="microseconds")}
    world.states["decks"]["detail"] = source_sync.json.dumps(detail)


def test_a_full_listing_the_pass_cuts_resumes_from_its_own_cursor(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    for n in range(1, 251):
        hub.issue(API, n, updated=n)
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 400)
    _sync()
    assert len(world.upserts) == 250
    # An ignore list changes every issue's revision; a full listing recomposes each one.
    item = _item(API, ignore_labels=["wontfix"])
    # No request: the turn lists the repository whole once its lists changed.
    world.sources = [dataclasses.replace(world.sources[0], items=[item])]
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 150)
    world.upserts.clear()
    _sync()
    # Two changed issues, then the full listing's first page and 48 of its second.
    assert len(world.upserts) == 150
    state = _repositories(world)[API]
    assert (state["phase"], state["full_since"]) == ("list", "2026-01-01T01:39:00.000Z")
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 400)
    world.upserts.clear()
    hub.requests.clear()
    _sync()
    # The listing of changes, then the full listing from its cursor, over two pages.
    assert _listings(hub, API) == [
        "2026-01-01T04:09:00.000Z",
        "2026-01-01T01:39:00.000Z",
        "2026-01-01T03:17:59.000Z",
    ]
    assert len(world.upserts) == 100  # issues 149 to 248
    state = _repositories(world)[API]
    assert (state["phase"], state["full_since"], state["status"]) == ("", "", "ok")
    # Once every issue carries the lists, the next turn lists changes alone.
    hub.requests.clear()
    _sync()
    assert _listings(hub, API) == ["2026-01-01T04:09:00.000Z"]


def test_a_full_listing_due_outlasts_a_listing_of_changes_that_waits(
    world: _World, hub: FakeGitHub
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    hub.issue(API, 1, updated=10)
    _sync()
    hub.issue(API, 2, updated=20)
    hub.comment(API, 2, body="Seen again.")
    _ask_full(world)
    # Issue 2's comments cannot be read on any pass it waits: each listing of changes ends
    # on it, and the turn of its last pass, which gives it up, settles the request.
    for _ in range(failures.GIVE_UP_PASSES):
        hub.queue("/graphql", httpx.Response(502))
        _sync()
    assert "full" not in _detail(world) and _repositories(world)[API]["phase"] == "list"
    # The full listing it asked for runs at the next turn all the same.
    hub.requests.clear()
    _sync()
    assert _listings(hub, API) == ["2026-01-01T00:19:00.000Z", ""]
    assert _repositories(world)[API]["phase"] == ""


def test_a_full_sync_asked_for_during_a_full_listing_lists_the_repository_again(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index.pass_budget import PassBudget

    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    for n in range(1, 251):
        hub.issue(API, n, updated=n)
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 400)
    _sync()
    _ask_full(world)
    # The full listing is cut after its first page.
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: len(_listings(hub, API)) >= 2)
    hub.requests.clear()
    _sync()
    state = _repositories(world)[API]
    assert (state["phase"], state["full_since"]) == ("list", "2026-01-01T01:39:00.000Z")
    begun = parse_iso_aware(state["full_started_at"])
    # Asked for again: the page the listing read is older than the request.
    _ask_full(world)
    asked = parse_iso_aware(_detail(world)["requested_at"])
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: False)
    hub.requests.clear()
    _sync()
    assert _listings(hub, API)[:2] == ["2026-01-01T04:09:00.000Z", ""]
    state = _repositories(world)[API]
    listed = parse_iso_aware(state["full_listed_at"])
    assert begun is not None and asked is not None and listed is not None
    assert begun < asked <= listed
    assert state["phase"] == "" and "full_started_at" not in state


def test_a_full_listing_resumed_over_turns_records_its_own_start(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    for n in range(1, 251):
        hub.issue(API, n, updated=n)
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 400)
    _sync()
    # An ignore-list change starts a full listing the pass cuts.
    item = _item(API, ignore_labels=["wontfix"])
    world.sources = [dataclasses.replace(world.sources[0], items=[item])]
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 150)
    _sync()
    begun = _repositories(world)[API]["full_started_at"]
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 400)
    _sync()
    state = _repositories(world)[API]
    assert (state["phase"], state["full_listed_at"]) == ("", begun)
    assert "full_started_at" not in state


def test_a_held_issue_its_suite_releases_is_written_by_a_full_listing(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.test_knowledge_source_sync import _suite_holds

    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    suite = _suite_holds(world, monkeypatch, github.address(API, 1))
    hub.issue(API, 1, updated=10)
    hub.issue(API, 2, updated=20)
    _sync()
    assert list(_upserted(world)) == ["github://acme/api/issues/2"]
    assert list(_detail(world)["checks_held"]) == ["acme/api#1"]
    # Unchanged since the stamp, the issue is named again by a full listing alone.
    suite["state"][github.address(API, 1)] = "satisfied"
    world.upserts.clear()
    hub.requests.clear()
    _sync()
    assert _listings(hub, API) == ["2026-01-01T00:19:00.000Z", ""]
    assert list(_upserted(world)) == ["github://acme/api/issues/1"]
    assert "checks_held" not in _detail(world)


def _held_then_released(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch, item: dict[str, Any]
) -> dict[str, Any]:
    """A turn whose required suite holds issue 1 of `item`'s repository and writes issue 2;
    the suite then passes issue 1's text. Returns the suite."""
    from tests.unit.test_knowledge_source_sync import _suite_holds

    world.sources = [dataclasses.replace(world.sources[0], items=[item])]
    suite = _suite_holds(world, monkeypatch, github.address(API, 1))
    hub.issue(API, 1, updated=10)
    hub.issue(API, 2, updated=20)
    _sync()
    assert list(_detail(world)["checks_held"]) == ["acme/api#1"]
    suite["state"][github.address(API, 1)] = "satisfied"
    world.upserts.clear()
    hub.requests.clear()
    return suite


def test_a_released_held_issue_that_is_gone_is_forgotten_by_the_full_listing(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    _held_then_released(world, hub, monkeypatch, _item(API))
    hub.issues[API] = [i for i in hub.issues[API] if i["number"] != 1]
    _sync()
    assert _listings(hub, API) == ["2026-01-01T00:19:00.000Z", ""]
    assert "checks_held" not in _detail(world) and world.upserts == []
    # Nothing is held any more: the next turn lists changes alone.
    hub.requests.clear()
    _sync()
    assert _listings(hub, API) == ["2026-01-01T00:19:00.000Z"]


def test_a_released_held_issue_now_ignored_is_forgotten(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    _held_then_released(world, hub, monkeypatch, _item(API, ignore_labels=["wontfix"]))
    hub.issue(API, 1, updated=30, labels=("wontfix",))
    _sync()
    assert "checks_held" not in _detail(world) and world.upserts == []
    hub.requests.clear()
    _sync()
    assert _listings(hub, API) == ["2026-01-01T00:29:00.000Z"]


def test_a_given_up_issue_is_tried_again_by_the_next_full_listing(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    hub.issue(API, 1, updated=10)
    hub.comment(API, 1, body="Seen again.")
    hub.queue("/graphql", httpx.Response(200, json={"errors": [{"type": "NOT_FOUND"}]}))
    _sync()
    assert world.upserts == []
    assert _detail(world)["file_waits"]["acme/api#1"][2] == "not_found"
    # Unchanged, it costs no fetch until a full listing grants it one more try.
    _sync()
    assert hub.graphql_numbers() == [1]
    monkeypatch.setattr(settings, "knowledge_source_sync_full_interval_seconds", 0)
    _sync()
    assert list(_upserted(world)) == ["github://acme/api/issues/1"]
    assert hub.graphql_numbers() == [1, 1]


def test_an_issue_changed_between_two_pages_moves_no_other_past_the_listing(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    hub.page_size = 2
    for n in range(1, 6):
        hub.issue(API, n, updated=9 + n)
    answer = hub.answer
    pages: list[str] = []

    def edited_after_the_first_page(request: httpx.Request) -> httpx.Response:
        response = answer(request)
        if request.url.path.endswith("/issues"):
            pages.append(request.url.params.get("since", ""))
            if len(pages) == 1:
                # Issue 1 moves to the end of the order: an offset next link would now
                # start past issue 3.
                hub.issue(API, 1, updated=30)
        return response

    monkeypatch.setattr(hub, "answer", edited_after_the_first_page)
    _sync()
    written = [inp.source_uri for inp, _ in world.upserts]
    assert sorted(set(written)) == [github.address(API, n) for n in range(1, 6)]
    # Issue 1 at its first change, then at its new one; every later page by change time.
    assert written.count(github.address(API, 1)) == 2
    assert pages[1] == "2026-01-01T00:10:59.000Z"  # a second before issue 2's change
    state = _repositories(world)[API]
    assert state["status"] == "ok" and state["documents"] == 5


def test_a_listing_of_unchanged_issues_stops_at_the_time_bound_between_pages(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index.pass_budget import PassBudget

    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    for n in range(1, 251):
        hub.issue(API, n, updated=n)
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 400)
    _sync()
    assert len(world.upserts) == 250
    _ask_full(world)
    hub.requests.clear()
    world.upserts.clear()
    # The time budget runs out once the listing of changes and one page of the full
    # listing, every issue on it unchanged, were asked.
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: len(_listings(hub, API)) >= 2)
    _sync()
    assert world.upserts == [] and _listings(hub, API) == ["2026-01-01T04:09:00.000Z", ""]
    detail = _detail(world)
    assert detail["status"] != "rate_limited" and detail["cut_reason"] == "time"
    state = _repositories(world)[API]
    assert (state["phase"], state["full_since"]) == ("list", "2026-01-01T01:39:00.000Z")
    assert state["status"] == "ok"
    # The next turn resumes the full listing from its cursor, not from the first page.
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: False)
    hub.requests.clear()
    _sync()
    listings = _listings(hub, API)
    assert listings[:2] == ["2026-01-01T04:09:00.000Z", "2026-01-01T01:39:00.000Z"]
    assert "" not in listings
    assert _repositories(world)[API]["phase"] == ""


def test_a_page_past_the_byte_bound_is_asked_again_in_smaller_pages(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.clients import github_issues

    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    for n in range(1, 31):
        hub.issue(API, n, updated=n, body=(f"Report {n}. " + "x" * 3000) if n <= 3 else "")
    # Pages of the 30 issues and of the first 25 pass the bound, the first 5 do not, and
    # neither do the 26 from the fifth on.
    monkeypatch.setattr(github_issues, "PAGE_MAX_BYTES", 12_000)
    _sync()
    assert len(world.upserts) == 30
    sizes = [r.url.params["per_page"] for r in hub.requests if r.url.path.endswith("/issues")]
    # The page after the small one is asked whole again.
    assert sizes == ["100", "25", "5", "100"]
    assert _repositories(world)[API]["status"] == "ok"
    # Past the smallest page, the repository is `no_access` and keeps its stamp.
    stamp = _repositories(world)[API]["stamp"]
    hub.issue(API, 31, updated=40, body="y" * 5000)
    monkeypatch.setattr(github_issues, "PAGE_MAX_BYTES", 2_000)
    _sync()
    state = _repositories(world)[API]
    assert (state["status"], state["status_reason"], state["stamp"]) == (
        "no_access",
        "too_large",
        stamp,
    )


def test_a_turn_cut_inside_a_repository_starts_the_next_turn_after_it(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(1, 151):
        hub.issue(API, n, updated=n)
    hub.issue(WEB, 1, updated=5)
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 100)
    _sync()
    assert {inp.source_uri.rpartition("/issues")[0] for inp, _ in world.upserts} == {
        "github://acme/api"
    }
    assert _detail(world)["github_next"] == WEB
    hub.requests.clear()
    _sync()
    # The repository after the cut one is read first; the cut one resumes after it.
    listed = [r.url.path for r in hub.requests if r.url.path.endswith("/issues")]
    assert listed[0] == f"/repos/{WEB}/issues"
    assert github.address(WEB, 1) in _upserted(world)
    assert _repositories(world)[API]["stamp"] > "2026-01-01T01:39:00.000Z"


def test_the_installation_s_list_is_read_only_as_far_as_it_names_the_items(
    world: _World, hub: FakeGitHub
) -> None:
    for n in range(250):
        hub.repo(f"acme/r{n:03d}")
    hub.issue(API, 1, updated=10)
    _sync()
    # Both items are on the list's first page: its two other pages are not asked.
    assert hub.paths().count("/installation/repositories") == 1
    assert _repositories(world)[WEB]["status"] == "ok"


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (httpx.ConnectError("refused"), "unreachable"),
        (httpx.Response(200, content=b"<html>"), "bad_answer"),
        (httpx.Response(503), "http_503"),
    ],
)
def test_a_listing_that_fails_names_why(
    world: _World,
    hub: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
    answer: httpx.Response | Exception,
    reason: str,
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    hub.issue(API, 1, updated=10)
    served = hub.answer

    def failing(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/issues"):
            return served(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(hub, "answer", failing)
    _sync()
    state = _repositories(world)[API]
    assert (state["status"], state["status_reason"]) == ("no_access", reason)


def test_a_credential_no_root_opens_is_logged_for_the_operator(
    world: _World, hub: FakeGitHub, caplog: pytest.LogCaptureFixture
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], credential_enc="not-sealed-here")]
    with caplog.at_level("WARNING"):
        _sync()
    assert _detail(world)["status"] == "credential_invalid" and hub.requests == []
    assert any("opens under no root" in r.getMessage() for r in caplog.records)


def test_a_turn_that_leaves_every_repository_listed_whole_reads_the_source_s_fields(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: list[int] = []
    monkeypatch.setattr(
        source_sync.catalog_probe,
        "record_fields",
        lambda _src, *, read: recorded.append(read),
    )
    hub.issue(API, 1, updated=10)
    hub.comment(API, 1, body="First.")
    hub.issue(WEB, 2, updated=10)
    hub.queue("/graphql", httpx.Response(502))
    _sync()
    # The issue of acme/api waits on its comments: that repository is not listed whole.
    assert "full_listed_at" not in _repositories(world)[API] and recorded == []
    _sync()
    assert len(recorded) == 1 and recorded[0] > 0
    _sync()
    # No full listing was due, so none ended: the fields stand.
    assert len(recorded) == 1

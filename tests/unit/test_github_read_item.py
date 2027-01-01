"""The fresh read of a cited `github` issue (server/knowledge/app/read_item_github.py)
against the GitHub API of `tests.unit.github_issues_fake`: what each answer of an issue's
lookup reads, the revision it compares with the copy's, what goes upstream and when
nothing does, and the installation token one process keeps. Every repository, issue and
comment is made up here."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.clients import github_issues, upstream_draw
from server.clients.upstream_draw import DrawScope
from server.core import github_values, ttl_cache
from server.core.datetimes import parse_iso_aware
from server.core.fresh import FreshItem, FreshUnavailable
from server.core.secrets_at_rest import seal
from server.knowledge.app import read_item, read_item_github, source_sync
from server.knowledge.app.read_item import ItemRead, ReadOptions, ReadUnavailable
from server.knowledge.app.read_item_github import item_read, read_github_item
from server.knowledge.domain.kinds import github
from server.knowledge.domain.kinds.issues import default_event_fields
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as source_store
from server.live.app import fresh
from tests.fixtures.live.registrations import reach
from tests.unit.clock_fake import ManualClock
from tests.unit.github_issues_fake import FakeGitHub, at, credential, pem
from tests.unit.test_knowledge_source_sync import _source as _sync_source
from tests.unit.test_knowledge_source_sync import _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.upstream_budget_fake import FakeBudgets

API, WEB = "acme/api", "acme/web"
ISSUE = github.address(API, 1)
DEFAULT_FIELDS = default_event_fields("github")
LOOKUP = f"/repos/{API}/issues/1"
MOVED = "https://api.github.com/repositories/{}/issues/9"


def _item(full_name: str, **kw: Any) -> dict[str, Any]:
    owner, name = full_name.split("/")
    return {"type": "repository", "id": full_name, "owner": owner, "name": name, **kw}


def _source(*, org: str = "acme", items: list[dict[str, Any]] | None = None) -> KnowledgeSource:
    return KnowledgeSource(
        org, "team", "issues", "github", "src-1", items=items if items is not None else [_item(API)]
    )


def _attested(*covered: tuple[int, str]) -> dict[str, Any]:
    """The kind options of a source whose stored statement covers `covered` (id, name)."""
    return {"private_repositories_attested": github.attestation({"at": at(0)}, covered)}


@pytest.fixture(scope="module")
def key() -> tuple[str, Any]:
    return pem()


@pytest.fixture
def hub(key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch, draw_scope: DrawScope) -> FakeGitHub:
    fake = FakeGitHub(key[1]).install(monkeypatch)
    fake.repo(API)
    fake.repo(WEB)
    return fake


class _States:
    """The source's sync state as the reader reads it: GitHub's id of each repository a
    turn listed and whether it found it private. `down` makes the read raise; `reads`
    counts the reads."""

    def __init__(self, repositories: dict[str, Any]) -> None:
        self.repositories = repositories
        self.down = False
        self.reads = 0

    async def read_states(
        self, org: str, namespace: str, names: Mapping[str, str]
    ) -> dict[str, dict[str, str]]:
        self.reads += 1
        if self.down:
            raise ConnectionError("the state store is down")
        detail = json.dumps({"github_repositories": self.repositories})
        return {name: {"detail": detail} for name in names}


@pytest.fixture
def states(monkeypatch: pytest.MonkeyPatch, hub: FakeGitHub) -> _States:
    held = _States({k: {"repo_id": r.repo_id, "private": r.private} for k, r in hub.repos.items()})
    monkeypatch.setattr(source_store, "read_states", held.read_states)
    return held


def _opts(key: str, **over: Any) -> ReadOptions:
    values: dict[str, Any] = {
        "text": False,
        "deadline": time.monotonic() + 5,
        "credential": credential(key),
    }
    values.update(over)
    return ReadOptions(**values)


def _draws(budgets: FakeBudgets) -> dict[str, int]:
    """The draws each method class took from the budget."""
    return {k.method_class: budgets.grants(k) for k in budgets.rows if budgets.grants(k)}


async def _read(key: tuple[str, Any], address: str = ISSUE, **over: Any) -> Any:
    src = over.pop("src", None) or _source()
    return await read_github_item(src, address, _opts(key[0], **over))


# --- what a lookup answers ---------------------------------------------------------------


async def test_a_closed_issue_reads_present_with_the_revision_its_copy_holds(
    hub: FakeGitHub, states: _States, key: tuple[str, Any]
) -> None:
    hub.issue(API, 1, updated=10, title="Login fails", labels=("bug", "p1"), state="closed")
    got = await _read(key)
    assert got == ItemRead(
        state="present",
        revision=at(10),
        source_modified_at=parse_iso_aware(at(10)),
        status="closed",
        title="#1 Login fails",
        permalink=f"https://github.com/{API}/issues/1",
    )
    assert hub.lookups() == [LOOKUP]


async def test_an_ignore_list_moves_the_revision_as_the_turn_stamps_it(
    hub: FakeGitHub, states: _States, key: tuple[str, Any]
) -> None:
    hub.issue(API, 1, updated=10, labels=("bug",))
    item = _item(API, ignore_labels=["wontfix"])
    got = await _read(key, src=_source(items=[item]))
    assert isinstance(got, ItemRead)
    assert got.revision == f"{at(10)}#{github.revision_digest(item, DEFAULT_FIELDS)}"


def _turned(world: _World, key: tuple[str, Any], item: dict[str, Any]) -> KnowledgeSource:
    """A github source holding the repository `item`, once a sync turn wrote its copies and
    its state."""
    src = dataclasses.replace(
        _sync_source(),
        kind="github",
        config={},
        items=[item],
        credential_enc=seal("knowledge_sources.credential", credential(key[0])),
    )
    world.sources = [src]
    asyncio.run(source_sync.run_sync())
    return src


def _live_read(src: KnowledgeSource, key: tuple[str, Any]) -> Any:
    """The fresh read of ISSUE in the draw scope a live leg opens."""

    async def read() -> Any:
        with upstream_draw.scope(
            src.org, "live", credential_id="source:test", upstream="test", principal="live"
        ):
            return await read_github_item(src, ISSUE, _opts(key[0]))

    return asyncio.run(read())


@pytest.mark.parametrize("ignore", [{}, {"ignore_labels": ["wontfix"]}])
def test_the_revision_equals_the_one_the_sync_turn_stored(
    world: _World, key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch, ignore: dict[str, Any]
) -> None:
    """A turn writes the copy and its repository's id; the reader reads that same state and
    answers the revision the copy holds, so an unchanged issue reads unchanged."""
    hub = FakeGitHub(key[1]).install(monkeypatch)
    hub.repo(API)
    hub.issue(API, 1, updated=10, labels=("bug", "p1"), state="closed")
    src = _turned(world, key, _item(API, **ignore))
    stored = world.docs[ISSUE]["metadata"]["source_revision"]
    got = _live_read(src, key)
    assert isinstance(got, ItemRead) and got.state == "present"
    assert got.revision == stored
    assert ("#" in stored) == bool(ignore)


def test_a_repository_made_private_since_its_add_reads_no_access_unsent(
    world: _World, key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its turn keeps the copies it made while the repository was public and reads it no
    more; the fresh read of such a copy sends nothing either."""
    hub = FakeGitHub(key[1]).install(monkeypatch)
    hub.repo(API)
    hub.issue(API, 1, updated=10)
    src = _turned(world, key, _item(API))
    assert ISSUE in world.docs
    hub.repos[API].private = True
    asyncio.run(source_sync.run_sync())
    assert ISSUE in world.docs
    hub.requests.clear()
    assert _live_read(src, key) == ItemRead(state="no_access")
    assert hub.requests == []


@pytest.mark.parametrize("status", [404, 410])
async def test_a_deleted_issue_reads_gone(
    hub: FakeGitHub, states: _States, key: tuple[str, Any], status: int
) -> None:
    hub.issue(API, 1, updated=10)
    hub.queue(LOOKUP, httpx.Response(status, json={"message": "Not Found"}))
    assert await _read(key) == ItemRead(state="gone", status="deleted")


async def test_an_issue_transferred_to_another_repository_reads_moved(
    hub: FakeGitHub, states: _States, key: tuple[str, Any]
) -> None:
    hub.queue(LOOKUP, httpx.Response(301, headers={"location": MOVED.format(2000)}))
    assert await _read(key) == ItemRead(state="moved")


async def test_a_renamed_repository_reads_unknown_never_moved(
    hub: FakeGitHub, states: _States, key: tuple[str, Any]
) -> None:
    """The redirect names the same repository id the turn recorded: the issue is still
    the repository's under its new name."""
    same = MOVED.format(hub.repos[API].repo_id)
    hub.queue(LOOKUP, httpx.Response(301, headers={"location": same}))
    assert await _read(key) == ItemRead(state="unknown")


async def test_a_pull_request_at_the_number_reads_unknown(
    hub: FakeGitHub, states: _States, key: tuple[str, Any]
) -> None:
    entry = hub.issue(API, 1, updated=10, pull_request=True)
    hub.queue(LOOKUP, httpx.Response(200, json=entry))
    assert await _read(key) == ItemRead(state="unknown")


async def test_a_pull_request_s_address_reads_unknown_unsent(
    hub: FakeGitHub, states: _States, key: tuple[str, Any], upstream_budgets: FakeBudgets
) -> None:
    """Its sync and the revalidation of the open ones read a pull request again."""
    hub.issue(API, 1, updated=10, pull_request=True)
    assert await _read(key, "github://acme/api/pull/1") == ItemRead(state="unknown")
    assert hub.requests == [] and _draws(upstream_budgets) == {}
    assert states.reads == 1


async def test_an_issue_of_a_repository_named_pull_reads_present(
    hub: FakeGitHub, states: _States, key: tuple[str, Any]
) -> None:
    named = "acme/pull"
    hub.repo(named)
    states.repositories[named] = {"repo_id": hub.repos[named].repo_id, "private": False}
    hub.issue(named, 12, updated=10)
    got = await _read(key, github.address(named, 12), src=_source(items=[_item(named)]))
    assert isinstance(got, ItemRead) and (got.state, got.title) == ("present", "#12 Issue 12")
    assert hub.lookups() == [f"/repos/{named}/issues/12"]


@pytest.mark.parametrize(
    ("outcome", "issue", "state"),
    [
        ("gone", None, "gone"),
        ("moved", None, "moved"),
        ("renamed", None, "unknown"),
        ("present", None, "unknown"),
        ("present", {"number": 2, "pull_request": {}}, "unknown"),
        ("present", {"number": 2, "state": "open", "updated_at": at(1)}, "present"),
    ],
)
def test_item_read_maps_each_outcome(
    outcome: str, issue: dict[str, Any] | None, state: str
) -> None:
    from server.clients.github_issues import IssueLookup

    assert item_read(IssueLookup(outcome, issue), digest="").state == state  # type: ignore[arg-type]


def test_an_issue_without_a_time_or_known_state_reads_no_revision_or_status() -> None:
    from server.clients.github_issues import IssueLookup

    got = item_read(IssueLookup("present", {"number": 3, "state": "draft"}), digest="ab")
    assert (got.revision, got.status, got.source_modified_at) == (None, None, None)


# --- what the upstream refuses -----------------------------------------------------------


async def test_a_403_that_is_no_rate_limit_reads_no_access(
    hub: FakeGitHub, states: _States, key: tuple[str, Any]
) -> None:
    hub.queue(LOOKUP, httpx.Response(403, json={"message": "Resource not accessible"}))
    assert await _read(key) == ItemRead(state="no_access")


async def test_a_401_reads_a_refused_credential(
    hub: FakeGitHub, states: _States, key: tuple[str, Any]
) -> None:
    hub.queue(LOOKUP, httpx.Response(401, json={"message": "Bad credentials"}))
    assert await _read(key) == ReadUnavailable("credential")


async def test_an_installation_that_may_write_reads_a_refused_credential(
    hub: FakeGitHub, states: _States, key: tuple[str, Any]
) -> None:
    hub.permissions = {"issues": "write", "metadata": "read"}
    assert await _read(key) == ReadUnavailable("credential")
    assert hub.lookups() == []


@pytest.mark.parametrize("stored", ["", "not json", json.dumps({"app_id": "1"})])
async def test_a_credential_that_does_not_parse_reads_refused_with_nothing_sent(
    hub: FakeGitHub, states: _States, key: tuple[str, Any], stored: str
) -> None:
    assert await _read(key, credential=stored) == ReadUnavailable("credential")
    assert hub.requests == []


# Fails when a lookup's own ValueError is read as a credential that no longer parses.
async def test_a_lookup_s_input_error_is_no_refused_credential(
    hub: FakeGitHub, states: _States, key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def lookup(*_: Any, **__: Any) -> Any:
        raise github_values.FeedInputError("repository must be owner/name")

    monkeypatch.setattr(github_issues, "lookup", lookup)
    with pytest.raises(github_values.FeedInputError):
        await _read(key)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(429, headers={"retry-after": "120"}),
        httpx.Response(403, headers={"x-ratelimit-remaining": "0", "retry-after": "120"}),
    ],
    ids=["429", "403_remaining_0"],
)
async def test_a_rate_limit_reads_rate_limited_with_its_wait(
    hub: FakeGitHub, states: _States, key: tuple[str, Any], response: httpx.Response
) -> None:
    hub.queue(LOOKUP, response)
    got = await _read(key)
    assert isinstance(got, ReadUnavailable) and got.reason == "rate_limited"
    assert got.retry_after_s == 120


async def test_a_server_error_or_no_answer_reads_nothing(
    hub: FakeGitHub, states: _States, key: tuple[str, Any]
) -> None:
    """Neither reads as gone: the copy is served as it is."""
    hub.queue(LOOKUP, httpx.Response(502))
    assert await _read(key) == ReadUnavailable("unavailable")
    real = hub.answer

    def timeout(request: httpx.Request) -> httpx.Response:
        if request.url.path == LOOKUP:
            raise httpx.ReadTimeout("no answer", request=request)
        return real(request)

    hub.answer = timeout  # type: ignore[method-assign]
    assert await _read(key) == ReadUnavailable("unavailable")


# --- what is checked before any request --------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        github.address("acme/other", 1),  # a repository the source does not hold
        "github://acme/api/pulls/1",
        "github://acme/api/issues/0",
        "https://github.com/acme/api/issues/1",
    ],
)
async def test_an_address_outside_the_sources_repositories_reads_no_access_unsent(
    hub: FakeGitHub,
    states: _States,
    key: tuple[str, Any],
    upstream_budgets: FakeBudgets,
    address: str,
) -> None:
    assert await _read(key, address) == ItemRead(state="no_access")
    assert hub.requests == [] and _draws(upstream_budgets) == {}
    assert states.reads == 0


async def test_a_repository_no_turn_listed_reads_no_access_unsent(
    hub: FakeGitHub, states: _States, key: tuple[str, Any], upstream_budgets: FakeBudgets
) -> None:
    """Without the id the turn recorded, a redirect could not be told a transfer from a
    rename, so nothing is asked."""
    states.repositories = {API: {"phase": "first_listing"}}
    assert await _read(key) == ItemRead(state="no_access")
    # A pull request's address there reads as its issues' do: no turn reads it again.
    assert await _read(key, "github://acme/api/pull/1") == ItemRead(state="no_access")
    assert hub.requests == [] and _draws(upstream_budgets) == {}


@pytest.mark.parametrize(
    "entry",
    [
        {"private": True, "status": "no_access", "status_reason": "private_unattested"},
        {"private": True, "status": "rate_limited"},
        {"status": "ok"},  # no privacy recorded
        # A turn that records no privacy found it private and kept the earlier `private`.
        {"private": False, "status": "no_access", "status_reason": "private_unattested"},
    ],
)
async def test_a_private_repository_no_statement_covers_reads_no_access_unsent(
    hub: FakeGitHub,
    states: _States,
    key: tuple[str, Any],
    upstream_budgets: FakeBudgets,
    entry: dict[str, Any],
) -> None:
    hub.issue(API, 1, updated=10)
    repo_id = hub.repos[API].repo_id
    states.repositories = {API: {"repo_id": repo_id, **entry}}
    assert await _read(key) == ItemRead(state="no_access")
    # A statement given for another id, of a repository deleted and made again since.
    other = dataclasses.replace(_source(), kind_options=_attested((repo_id + 1, API)))
    assert await _read(key, src=other) == ItemRead(state="no_access")
    assert hub.requests == [] and _draws(upstream_budgets) == {}
    # The statement that covers its id reads it, as its turn does.
    covered = dataclasses.replace(_source(), kind_options=_attested((repo_id, API)))
    got = await _read(key, src=covered)
    assert isinstance(got, ItemRead) and got.state == "present"


async def test_a_sync_state_that_cannot_be_read_reads_nothing_unsent(
    hub: FakeGitHub, states: _States, key: tuple[str, Any]
) -> None:
    states.down = True
    assert await _read(key) == ReadUnavailable("unavailable")
    assert hub.requests == []


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), ("0", None), (0, None), ("12a", None), ("١٢٣", None), ("123", 123), (123, 123)],
)
def test_repo_id_in_takes_only_a_positive_id(value: Any, expected: int | None) -> None:
    entry = {} if value is None else {"repo_id": value}
    detail = {"github_repositories": {API: entry}}
    assert github.repo_id_in(detail, API) == expected
    assert github.repo_id_in({"github_repositories": {}}, API) is None
    assert github.repo_id_in({}, API) is None


@pytest.mark.parametrize(
    ("entry", "covered", "expected"),
    [
        ({"repo_id": 7, "private": False}, (), 7),
        ({"repo_id": 7, "private": True}, (7,), 7),
        ({"repo_id": 7, "private": True}, (), None),
        ({"repo_id": 7, "private": True}, (8,), None),
        ({"repo_id": 7, "private": "false"}, (), None),
        ({"repo_id": 7}, (), None),
        ({"repo_id": 7}, (7,), 7),
        ({"private": False}, (), None),
        ({"repo_id": 7, "private": False, "status_reason": "private_unattested"}, (), None),
        ({"repo_id": 7, "private": False, "status_reason": "private_unattested"}, (7,), 7),
    ],
)
def test_readable_id_reads_a_private_repository_only_under_a_statement_of_its_id(
    entry: dict[str, Any], covered: tuple[int, ...], expected: int | None
) -> None:
    detail = {"github_repositories": {API: entry}}
    options = _attested(*((i, API) for i in covered)) if covered else {}
    assert github.readable_id(detail, API, options) == expected


# --- what a read costs and writes --------------------------------------------------------


async def test_a_read_draws_once_per_call_and_writes_nothing(
    hub: FakeGitHub, states: _States, key: tuple[str, Any], upstream_budgets: FakeBudgets
) -> None:
    hub.issue(API, 1, updated=10)
    before = json.dumps(states.repositories, sort_keys=True)
    await _read(key)
    assert _draws(upstream_budgets) == {"token": 1, "rest": 1}
    assert [r.method for r in hub.requests] == ["POST", "GET"]
    assert json.dumps(states.repositories, sort_keys=True) == before


async def test_the_text_is_composed_when_asked_and_kept_out_when_comments_fail(
    hub: FakeGitHub, states: _States, key: tuple[str, Any], upstream_budgets: FakeBudgets
) -> None:
    hub.comment(API, 1, body="Seen on the main branch too.", minute=7)
    hub.comment(API, 1, body="Spam.", minute=8, minimized=True)
    hub.issue(API, 1, updated=10, body="Sign-in loops back to the form.")
    got = await _read(key, text=True)
    assert isinstance(got, ItemRead) and got.text is not None
    assert "Sign-in loops back to the form." in got.text
    assert "Seen on the main branch too." in got.text and "Spam." not in got.text
    assert _draws(upstream_budgets) == {"token": 1, "rest": 1, "graphql": 1}
    # The copy's own revision asks no text.
    hub.requests.clear()
    same = await _read(key, text=True, stored_revision=at(10))
    assert isinstance(same, ItemRead) and same.text is None and hub.graphql_numbers() == []
    hub.queue("/graphql", httpx.Response(502))
    failed = await _read(key, text=True)
    assert isinstance(failed, ItemRead)
    assert (failed.state, failed.revision, failed.text) == ("present", at(10), None)


@pytest.mark.parametrize(
    ("issue", "ignore"),
    [
        ({"labels": ("Wontfix",)}, {"ignore_labels": ["wontfix"]}),
        ({"login": "Release-Helper"}, {"ignore_issue_authors": ["release-helper"]}),
    ],
    ids=["label", "issue-author"],
)
async def test_an_issue_an_ignore_list_leaves_out_reads_present_with_no_text(
    hub: FakeGitHub,
    states: _States,
    key: tuple[str, Any],
    issue: dict[str, Any],
    ignore: dict[str, Any],
) -> None:
    """Fails when a fresh read hands back the text of an issue its sync never stores, by
    an ignored label or issue author."""
    hub.issue(API, 1, updated=10, body="Sign-in loops back to the form.", **issue)
    got = await _read(key, src=_source(items=[_item(API, **ignore)]), text=True)
    assert isinstance(got, ItemRead)
    assert (got.state, got.text) == ("present", None)


async def test_one_token_serves_the_reads_of_one_org_and_credential(
    hub: FakeGitHub, states: _States, key: tuple[str, Any], upstream_budgets: FakeBudgets
) -> None:
    hub.issue(API, 1, updated=10)
    await _read(key)
    await _read(key)
    assert _draws(upstream_budgets) == {"token": 1, "rest": 2}
    mints = lambda: sum(r.method == "POST" for r in hub.requests)  # noqa: E731
    # A 401 drops the token: the next read mints and checks again.
    hub.queue(LOOKUP, httpx.Response(401))
    assert await _read(key) == ReadUnavailable("credential")
    assert mints() == 1
    assert isinstance(await _read(key), ItemRead) and mints() == 2
    # Another org with the same credential, and a rotated credential, mint their own.
    await _read(key, src=_source(org="globex"))
    assert mints() == 3
    rotated, public = pem()
    hub.public_key = public
    assert isinstance(await _read((rotated, public)), ItemRead) and mints() == 4


# Fails when concurrent reads that find no token each mint their own.
async def test_concurrent_reads_join_one_mint(
    hub: FakeGitHub, states: _States, key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    hub.issue(API, 1, updated=10)
    minting = github_issues.installation

    async def installation(app: Any) -> Any:
        await asyncio.sleep(0)  # the mint in flight: the other reads start meanwhile
        return await minting(app)

    monkeypatch.setattr(github_issues, "installation", installation)
    reads = await asyncio.gather(*(_read(key) for _ in range(3)))
    assert all(isinstance(r, ItemRead) for r in reads)
    assert sum(r.method == "POST" for r in hub.requests) == 1


# Fails when the token's life runs from the mint's end, so a slow mint is kept past it.
async def test_a_mint_that_outlasts_the_token_s_life_keeps_nothing(
    hub: FakeGitHub, states: _States, key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    hub.issue(API, 1, updated=10)
    clock = ManualClock(t=1000.0)
    seam = SimpleNamespace(monotonic=clock.monotonic)
    monkeypatch.setattr(read_item_github, "time", seam)
    monkeypatch.setattr(ttl_cache, "time", seam)
    minting = github_issues.installation

    async def slow(app: Any) -> Any:
        clock.advance(read_item_github.TOKEN_TTL_S + 1)
        return await minting(app)

    monkeypatch.setattr(github_issues, "installation", slow)
    assert isinstance(await _read(key), ItemRead)
    assert read_item_github._INSTALLATIONS.keys_where(lambda _: True) == []
    assert isinstance(await _read(key), ItemRead)
    assert sum(r.method == "POST" for r in hub.requests) == 2


# Fails when a refusal of one token drops the newer token another read minted meanwhile.
async def test_a_refused_token_drops_itself_never_a_newer_one(
    hub: FakeGitHub, states: _States, key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    hub.issue(API, 1, updated=10)
    await _read(key)
    cache = read_item_github._INSTALLATIONS
    (cache_key,) = cache.keys_where(lambda _: True)
    held = cache.get(cache_key)
    assert held is not None
    newer = dataclasses.replace(held, token="newer")

    async def lookup(*_: Any, **__: Any) -> Any:
        cache.put(cache_key, newer)  # another read minted while this lookup ran
        raise github_issues.CredentialRefused("github issue: http_401", status=401)

    monkeypatch.setattr(github_issues, "lookup", lookup)
    assert await _read(key) == ReadUnavailable("credential")
    assert cache.get(cache_key) is newer


# --- registration, scope and older replicas -----------------------------------------------


def _fresh_item() -> FreshItem:
    """The cited copy of ISSUE, as `knowledge.get` hands it to the fresh read."""
    return FreshItem(
        org="acme",
        namespace="team",
        source_name="issues",
        kind="github",
        upstream_id="1",
        stored_revision=at(10),
        stored_sha256="ab" * 32,
        mirrored=False,
        source_uri=ISSUE,
    )


def test_the_reader_is_registered_on_a_fresh_import() -> None:
    """Only the registry is imported, as the fresh read imports it."""
    code = (
        "from server.knowledge.app import read_item\n"
        "entry = read_item.reader_for('github')\n"
        "assert entry is not None, 'no github reader'\n"
        "print(entry.reader.__name__)\n"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        check=False,
        cwd=Path(__file__).resolve().parents[2],
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "read_github_item"


async def test_no_binding_is_not_gone(
    hub: FakeGitHub, states: _States, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replica whose build registers no github reader answers `no_binding`, so the copy
    is served as stored and nothing is asked upstream."""
    assert read_item.reader_for("github") is not None
    monkeypatch.delitem(read_item.READERS, "github")
    got = await fresh.verify(_fresh_item(), reach(), deadline=time.monotonic() + 5)
    assert got == FreshUnavailable(reason="no_binding")
    assert hub.requests == [] and states.reads == 0


async def test_a_caller_outside_the_sources_scope_never_reaches_the_reader(
    hub: FakeGitHub, states: _States, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another org's caller, and one that may not read the source's namespace, are refused
    before the registered reader runs: nothing of the source's state is read and nothing
    goes upstream, though the reader binds the address."""
    entry = read_item.reader_for("github")
    assert entry is not None and entry.binds(ISSUE)
    calls: list[str] = []

    async def counted(src: KnowledgeSource, address: str, opts: ReadOptions) -> Any:
        calls.append(address)
        return await entry.reader(src, address, opts)

    monkeypatch.setitem(read_item.READERS, "github", dataclasses.replace(entry, reader=counted))
    for over in ({"org": "globex"}, {"team": False}):
        got = await fresh.verify(_fresh_item(), reach(**over), deadline=time.monotonic() + 5)
        assert got == FreshUnavailable(reason="not_permitted")
    assert calls == [] and hub.requests == [] and states.reads == 0


def test_the_reader_module_registers_the_github_kind() -> None:
    entry = read_item.reader_for("github")
    assert entry is not None and entry.reader is read_item_github.read_github_item

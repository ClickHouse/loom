"""The facts a `github` source's turn reads for the links its derive makes
(server/clients/github_issues.py, server/knowledge/app/source_sync_github.py): an issue's
first comment page asks its duplicate marks and the pull requests that close it only when
they count, a pull request's detail reads its commits up to the bound, a revalidation reads them only
for a pull request it writes, and each document stores what was read. Defects these fail
on: asking the pull requests that close an issue of an installation that cannot read them
(GitHub refuses the whole query), a query for an issue with nothing to ask, a commit page
read past the bound or after an empty one, commit pages read for a revalidation that
writes nothing, a pull request closed unmerged stored as closing an issue, and an item
that names one of a repository the installation does not cover failing its whole read,
or an error at such a field's count swallowed with it. Every repository, issue, pull
request and commit is made up here."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import httpx
import pytest

from server.clients import github_issues
from server.knowledge.domain.kinds import github, github_pulls
from server.settings import settings
from tests.unit.github_issues_fake import (
    APP_ID,
    INSTALLATION,
    READ_ONLY,
    TOKEN,
    FakeGitHub,
)
from tests.unit.test_github_pulls_turn import _revalidation_due
from tests.unit.test_knowledge_source_sync import _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.test_knowledge_source_sync_github import API, _item, _sync, _upserted
from tests.unit.test_knowledge_source_sync_github import hub as hub  # the fixture
from tests.unit.test_knowledge_source_sync_github import key as key  # the fixture

pytestmark = pytest.mark.usefixtures("draw_scope")

READS_PULLS = {**READ_ONLY, "pull_requests": "read"}
ISSUE = "github://acme/api/issues/3"


def _inst(permissions: dict[str, str] = READS_PULLS) -> github_issues.Installation:
    return github_issues.Installation(TOKEN, INSTALLATION, APP_ID, permissions)


def _asked(hub: FakeGitHub) -> list[dict[str, Any]]:
    """The variables of each GraphQL query, in order."""
    return [json.loads(r.content)["variables"] for r in hub.requests if r.url.path == "/graphql"]


def _oid(n: int) -> str:
    return f"{n:040x}"


def _commit_pages(hub: FakeGitHub) -> list[str]:
    """The cursor of each earlier page of a pull request's commits asked, in order."""
    asked = [json.loads(r.content) for r in hub.requests if r.url.path == "/graphql"]
    return [
        b["variables"]["before"]
        for b in asked
        if "commits(" in b["query"] and "comments(" not in b["query"]
    ]


# ---- the client ----


async def test_the_first_comment_page_asks_the_issue_s_facts_and_no_later_page_does(
    hub: FakeGitHub,
) -> None:
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 3, updated=1, state="closed", state_reason="duplicate")
    for n in range(150):
        hub.comment(API, 3, body=f"{n:03d}", minute=n)
    hub.duplicate(API, 3, (API, 1), minute=200)
    hub.closed_by[(API, 3)] = [(API, 12)]
    nodes, total, facts = await github_issues.issue_thread(
        _inst(), API, 3, max_bytes=1_000_000, duplicates=True, pulls=True
    )
    assert (len(nodes), total) == (150, 150)
    assert github.issue_facts({"number": 3, "state_reason": "duplicate"}, facts, API) == {
        github.DUPLICATE_OF_KEY: ["github://acme/api/issues/1"],
        github.CLOSED_BY_KEY: ["github://acme/api/pull/12"],
    }
    first, second = _asked(hub)
    assert (first["duplicates"], first["pulls"]) == (True, True)
    assert "duplicates" not in second and "pulls" not in second
    # Unasked, the query sends neither flag and answers no fact.
    hub.requests.clear()
    _, _, facts = await github_issues.issue_thread(_inst(), API, 3, max_bytes=100)
    assert facts == {} and "pulls" not in _asked(hub)[0]


async def test_the_detail_reads_earlier_commit_pages_until_the_bound(hub: FakeGitHub) -> None:
    hub.issue(API, 12, updated=1, pull_request=True)
    hub.commits[(API, 12)] = [_oid(n + 1) for n in range(250)]
    hub.closing[(API, 12)] = [(API, 3), ("globex/web", 4)]
    node = await github_issues.pull_detail(_inst(), API, 12, max_bytes=1_000_000, commits_max=150)
    oids = [n["commit"]["oid"] for n in node["commits"]["nodes"]]
    # two pages of the newest, oldest first
    assert oids == [_oid(n + 1) for n in range(50, 250)]
    assert node["commits"]["totalCount"] == 250 and node["headRefOid"] == _oid(250)
    pages = [v for v in _asked(hub) if "last" not in v]
    assert [v["before"] for v in pages] == ["150"]
    # Without a bound only the detail's own page is read.
    hub.requests.clear()
    node = await github_issues.pull_detail(_inst(), API, 12, max_bytes=1_000_000)
    assert len(node["commits"]["nodes"]) == github_issues.COMMIT_PAGE and len(_asked(hub)) == 1


def _commits_answer(oids: list[str], cursor: str) -> httpx.Response:
    """An earlier commit page that names one more earlier page, at `cursor`."""
    page = {
        "pageInfo": {"hasPreviousPage": True, "startCursor": cursor},
        "nodes": [{"commit": {"oid": oid}} for oid in oids],
    }
    return httpx.Response(200, json={"data": {"repository": {"pullRequest": {"commits": page}}}})


@pytest.mark.parametrize(("oids", "asked"), [([], 1), ([_oid(1)], 2)])
async def test_an_answer_that_keeps_naming_an_earlier_commit_page_ends(
    hub: FakeGitHub, oids: list[str], asked: int
) -> None:
    """No page past one with no commit, and no more pages than the bound fills."""
    for _ in range(5):
        hub.queue("/graphql", _commits_answer(oids, "same"))
    first = {
        "totalCount": 10_000,
        "pageInfo": {"hasPreviousPage": True, "startCursor": "c"},
        "nodes": [{"commit": {"oid": _oid(2)}}],
    }
    await github_issues.pull_commits(_inst(), API, 12, {"commits": first}, commits_max=150)
    assert len(_commit_pages(hub)) == asked


CLOSING = ["repository", "pullRequest", "closingIssuesReferences"]


@pytest.mark.parametrize(
    ("error", "raised"),
    [
        ({"type": "FORBIDDEN", "path": [*CLOSING, "nodes", 0]}, None),
        ({"type": "NOT_FOUND", "path": [*CLOSING, "nodes", 0]}, None),
        # the field itself, an error of another type, and any other field still fail
        ({"type": "FORBIDDEN", "path": CLOSING}, github_issues.VendorError),
        ({"type": "FORBIDDEN", "path": [*CLOSING, "totalCount"]}, github_issues.VendorError),
        ({"type": "NOT_FOUND", "path": [*CLOSING, "pageInfo"]}, github_issues.NotFound),
        ({"type": "INTERNAL", "path": [*CLOSING, "nodes", 0]}, github_issues.VendorError),
        (
            {"type": "NOT_FOUND", "path": ["repository", "pullRequest", "comments", "nodes", 0]},
            github_issues.NotFound,
        ),
    ],
)
async def test_an_error_at_another_repository_s_item_leaves_only_that_item_out(
    hub: FakeGitHub, error: dict[str, Any], raised: type[Exception] | None
) -> None:
    node = {
        "number": 12,
        "closingIssuesReferences": {"nodes": [None, {"number": 3, **_named(API)}]},
    }
    answer = {"data": {"repository": {"pullRequest": node}}, "errors": [error]}
    hub.queue("/graphql", httpx.Response(200, json=answer))
    if raised is not None:
        with pytest.raises(raised):
            await github_issues.pull_detail(_inst(), API, 12, max_bytes=1_000)
        return
    found = await github_issues.pull_detail(_inst(), API, 12, max_bytes=1_000)
    assert github_pulls.detail_of(found).closes == (ISSUE,)


def _named(full_name: str) -> dict[str, Any]:
    return {"repository": {"nameWithOwner": full_name}}


# ---- the turn ----


def _items(world: _World, **kw: Any) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API, **kw)])]


def test_a_repository_whose_pulls_are_read_asks_each_issue_the_pulls_that_close_it(
    world: _World, hub: FakeGitHub
) -> None:
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 3, updated=10, state="closed", state_reason="completed")
    hub.closed_by[(API, 3)] = [(API, 12), ("globex/web", 7)]
    hub.issue(API, 12, updated=11, pull_request=True, merged=12)
    hub.closing[(API, 12)] = [(API, 3)]
    hub.commits[(API, 12)] = [_oid(1), _oid(2)]
    result = _sync()
    assert result.failed == 0 and result.changed == 2
    docs = _upserted(world)
    issue = docs[ISSUE].metadata
    assert issue[github.CLOSED_BY_KEY] == [
        "github://acme/api/pull/12",
        "github://globex/web/pull/7",
    ]
    assert github.DUPLICATE_OF_KEY not in issue
    pull = docs["github://acme/api/pull/12"].metadata
    assert pull[github.CLOSES_KEY] == [ISSUE]
    # the merge commit, the head commit, then the other
    assert pull[github.COMMITS_KEY] == [_oid(12), _oid(2), _oid(1)]
    # the issue had no comment: one query, which asked only the pulls that close it
    (asked,) = [v for v in _asked(hub) if v.get("number") == 3]
    assert asked.get("pulls") is True and "duplicates" not in asked


def test_a_pull_request_closed_unmerged_closes_nothing_on_either_side(
    world: _World, hub: FakeGitHub
) -> None:
    """GitHub lists a pull request closed unmerged among those that close an issue, and
    still answers the issues it would close: neither document stores it."""
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 3, updated=10)
    hub.closed_by[(API, 3)] = [(API, 12), (API, 13)]
    hub.issue(API, 12, updated=11, pull_request=True)
    hub.issue(API, 13, updated=12, pull_request=True, state="closed")
    for n in (12, 13):
        hub.closing[(API, n)] = [(API, 3)]
    assert _sync().failed == 0
    docs = _upserted(world)
    assert docs[ISSUE].metadata[github.CLOSED_BY_KEY] == ["github://acme/api/pull/12"]
    assert docs["github://acme/api/pull/12"].metadata[github.CLOSES_KEY] == [ISSUE]
    assert github.CLOSES_KEY not in docs["github://acme/api/pull/13"].metadata


def test_an_installation_that_cannot_read_pulls_is_never_asked_them(
    world: _World, hub: FakeGitHub
) -> None:
    _items(world, pulls=True)  # wanted, but the installation does not read them
    # No history field either: a history is asked with the issue's first comment page.
    world.sources = [dataclasses.replace(world.sources[0], kind_options={"issue_event_fields": []})]
    hub.issue(API, 3, updated=10)
    hub.issue(API, 4, updated=11, state="closed", state_reason="duplicate")
    hub.duplicate(API, 4, (API, 3), minute=20)
    result = _sync()
    assert result.failed == 0 and result.changed == 2
    docs = _upserted(world)
    assert docs["github://acme/api/issues/4"].metadata[github.DUPLICATE_OF_KEY] == [ISSUE]
    # The open issue with no comment and no fact to ask cost no query.
    numbers = [v["number"] for v in _asked(hub) if "number" in v]
    assert numbers == [4]
    assert all("pulls" not in v for v in _asked(hub))


def test_an_item_naming_one_of_a_repository_the_installation_does_not_cover_is_written(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GitHub answers such an item null, with an error at its path, beside the rest: the
    item is written with the facts it could read."""
    errors: list[str] = []
    real = hub.answer

    def answer(request: httpx.Request) -> httpx.Response:
        response = real(request)
        if request.url.path == "/graphql":
            errors.extend(e["path"][2] for e in response.json().get("errors", ()))
        return response

    monkeypatch.setattr(hub, "answer", answer)
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hidden = "acme/vault"
    hub.repo(hidden, private=True, installed=False)
    hub.issue(API, 3, updated=10, state="closed", state_reason="duplicate")
    hub.duplicate(API, 3, (hidden, 9), minute=20)
    hub.closed_by[(API, 3)] = [(hidden, 4), (API, 12)]
    hub.issue(API, 12, updated=11, pull_request=True)
    hub.closing[(API, 12)] = [(hidden, 5), (API, 3)]
    result = _sync()
    assert result.failed == 0 and result.changed == 2
    docs = _upserted(world)
    issue = docs[ISSUE].metadata
    assert issue[github.CLOSED_BY_KEY] == ["github://acme/api/pull/12"]
    assert github.DUPLICATE_OF_KEY not in issue
    assert docs["github://acme/api/pull/12"].metadata[github.CLOSES_KEY] == [ISSUE]
    # the answers held an error beside each item they left out
    assert sorted(errors) == [
        "closedByPullRequestsReferences",
        "closingIssuesReferences",
        "timelineItems",
    ]


def test_the_commits_a_turn_reads_follow_the_setting(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_change_alias_commits_max", 2)
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 12, updated=11, pull_request=True)
    hub.commits[(API, 12)] = [_oid(n + 1) for n in range(5)]
    assert _sync().failed == 0
    pull = _upserted(world)["github://acme/api/pull/12"].metadata
    assert pull[github.COMMITS_KEY] == [_oid(5), _oid(4)]
    assert pull[github.COMMITS_OMITTED_KEY] == 3


def test_a_revalidation_reads_earlier_commits_only_for_a_pull_request_it_writes(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_change_alias_commits_max", 200)
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 12, updated=11, pull_request=True)
    hub.commits[(API, 12)] = [_oid(n + 1) for n in range(150)]
    assert _sync().failed == 0
    uri = "github://acme/api/pull/12"
    assert len(world.docs[uri]["metadata"][github.COMMITS_KEY]) == 150
    # Read again with its text as stored: the detail's own commit page alone.
    hub.commits[(API, 12)].append(_oid(151))
    _revalidation_due(world, uri)
    hub.requests.clear()
    world.upserts.clear()
    _sync()
    assert world.upserts == [] and _commit_pages(hub) == []
    # A review changes its text: the earlier commits are read for the write.
    hub.review(API, 12, state="APPROVED", body="The retry is bounded now.", minute=14)
    _revalidation_due(world, uri)
    hub.requests.clear()
    _sync()
    assert _commit_pages(hub) == ["51"]
    assert len(world.docs[uri]["metadata"][github.COMMITS_KEY]) == 151

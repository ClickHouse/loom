"""The pull requests of a `github` source's repositories in its sync turn
(server/knowledge/app/source_sync_github.py) and its revalidation pass
(server/knowledge/app/revalidation_github.py), over the world and GitHub API of
test_knowledge_source_sync_github: which pull requests a turn writes, the listing that
reads the earlier ones once they are turned on, what turning them off retires, the node ids
of issues stored before documents carried them, what a turn of an earlier build listed, and
the open pull requests read again for edits their listing does not show, and how far that
read gets. Every repository, pull request and review is made up here."""

from __future__ import annotations

import copy
import dataclasses
import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.clients import page_step
from server.code.app.index.pass_budget import PassBudget
from server.core.datetimes import utc_now
from server.core.errors import ChecksRequiredError, ValidationError
from server.knowledge.app import (
    native_write,
    revalidation,
    revalidation_github,
    source_sync,
    source_sync_github,
)
from server.knowledge.app.revalidation import RevalidateResult
from server.knowledge.domain import sources as domain
from server.knowledge.domain.document_gate import HeldDocument
from server.knowledge.domain.kinds import github
from server.knowledge.domain.kinds.issues import default_event_fields
from server.knowledge.domain.source_fields import DOCUMENT_ID_KEY
from tests.unit.clock_fake import ManualClock
from tests.unit.github_issues_fake import INSTALLATION, READ_ONLY, FakeGitHub, at
from tests.unit.test_knowledge_source_sync import _detail, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.test_knowledge_source_sync_github import (
    API,
    _ask_full,
    _item,
    _removals,
    _repositories,
    _sync,
    _upserted,
)
from tests.unit.test_knowledge_source_sync_github import hub as hub  # the fixture
from tests.unit.test_knowledge_source_sync_github import key as key  # the fixture
from tests.unit.upstream_budget_fake import FakeBudgets

PULL = "github://acme/api/pull/2"
DEFAULT_FIELDS = default_event_fields("github")
NAMED_PULL = "acme/pull"  # a repository named as a pull request's address segment
READS_PULLS = {**READ_ONLY, "pull_requests": "read"}
RATE_LIMITED = httpx.Response(200, json={"errors": [{"type": "RATE_LIMITED"}]})


def _items(world: _World, **kw: Any) -> None:
    """The source holds the one repository `API`, its item with `kw`."""
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API, **kw)])]


def _state(world: _World) -> dict[str, Any]:
    return _repositories(world)[API]


def test_an_item_that_sets_pulls_writes_its_pull_requests_with_their_reviews(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    written: list[int] = []
    monkeypatch.setattr(
        source_sync_github, "record_change_request_written", lambda: written.append(1)
    )
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 1, updated=10, node_id="I_1")
    hub.issue(API, 2, updated=11, pull_request=True, node_id="I_2", labels=("export",))
    hub.comment(API, 2, body="Does this cover the bulk export?", minute=12)
    hub.review(API, 2, state="APPROVED", body="Ship it.", minute=13)
    result = _sync()
    assert result.failed == 0 and result.changed == 2
    docs = _upserted(world)
    assert set(docs) == {"github://acme/api/issues/1", PULL}
    pull = docs[PULL]
    assert pull.title == "#2 Issue 2" and pull.source_link == "https://github.com/acme/api/pull/2"
    assert "Does this cover the bulk export?" in pull.content
    assert "Review (approved):\n\nShip it." in pull.content
    assert "Pull request: main ← change-2" in pull.content
    meta = pull.metadata
    assert meta["ingested_from"] == "acme/api#2" and meta["source_change_state"] == "open"
    # The pull request's own node id, not its issue entry's; an issue keeps its entry's.
    assert meta[DOCUMENT_ID_KEY] == "PR_acme_api_2"
    assert docs["github://acme/api/issues/1"].metadata[DOCUMENT_ID_KEY] == "I_1"
    assert {"state:open", "label:export", "repository:acme/api"} <= set(pull.tags)
    assert written == [1]
    state = _state(world)
    assert (state["pulls_status"], state["ids_status"]) == ("ok", "ok")
    assert (state["documents"], state["pull_documents"]) == (2, 1)
    shown = domain.repositories_shown(_detail(world))[0]
    assert (shown["pulls_status"], shown["pull_documents"], shown["backfill_stamp"]) == (
        "ok",
        1,
        "",
    )


def test_a_source_removed_while_a_pull_request_is_written_stops_the_turn(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pull request's write reads its removed source as that pull request's
    failure: the turn would record a wait for it and write the next one."""
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 2, updated=11, pull_request=True)
    hub.issue(API, 4, updated=12, pull_request=True)

    async def gone(src: Any) -> Any:
        raise source_sync.SourceGone(src.name)

    monkeypatch.setattr(source_sync, "require_current", gone)
    _sync()
    assert hub.pull_numbers() == [2] and world.upserts == []
    assert "decks" not in world.states


def test_without_pulls_or_the_permission_a_pull_request_is_passed_over(
    world: _World, hub: FakeGitHub
) -> None:
    _items(world)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 1, updated=10)
    hub.issue(API, 2, updated=11, pull_request=True)
    _sync()
    assert set(_upserted(world)) == {"github://acme/api/issues/1"}
    assert _state(world)["pulls_status"] == "" and hub.pull_numbers() == []
    # The item sets it, but the installation does not read pull requests: the issues are
    # read and the turn does not fail.
    _items(world, pulls=True)
    hub.permissions = dict(READ_ONLY)
    hub.issue(API, 1, updated=20)
    result = _sync()
    assert result.failed == 0 and _state(world)["pulls_status"] == "missing_permission"
    assert PULL not in world.docs and hub.pull_numbers() == []


def test_turning_pulls_on_lists_the_repository_whole_for_the_earlier_ones(
    world: _World, hub: FakeGitHub
) -> None:
    _items(world)
    hub.issue(API, 1, updated=10)
    hub.issue(API, 2, updated=5, pull_request=True)
    hub.issue(API, 3, updated=20)
    _sync()
    stamp = _state(world)["stamp"]
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.requests.clear()
    _sync()
    # The pull request changed before the stamp: the listing of changes does not name
    # it, the full listing the switch started does.
    since = [r.url.params.get("since", "") for r in hub.requests if r.url.path.endswith("/issues")]
    assert since[0] == stamp and "" in since[1:]
    assert PULL in world.docs and hub.pull_numbers() == [2]
    state = _state(world)
    assert (state["pulls_status"], state["pull_documents"]) == ("ok", 1)


def test_a_rate_limit_defers_the_backfill_to_the_next_turn(
    world: _World, hub: FakeGitHub, upstream_budgets: FakeBudgets
) -> None:
    _items(world)
    hub.issue(API, 2, updated=5, pull_request=True)
    hub.issue(API, 3, updated=20)
    _sync()
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.queue("/graphql", httpx.Response(200, json={"errors": [{"type": "RATE_LIMITED"}]}))
    _sync()
    state = _state(world)
    assert (state["status"], state["pulls_status"]) == ("rate_limited", "deferred")
    assert domain.repositories_shown(_detail(world))[0]["pulls_status"] == "deferred"
    assert PULL not in world.docs
    upstream_budgets.advance(600)  # past the rate limit's pause
    _sync()
    assert PULL in world.docs and _state(world)["pulls_status"] == "ok"


def test_turning_pulls_off_retires_the_stored_ones_by_rule(world: _World, hub: FakeGitHub) -> None:
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 1, updated=10)
    hub.issue(API, 2, updated=11, pull_request=True)
    _sync()
    assert PULL in world.docs
    _items(world)
    _sync()
    assert PULL not in world.docs and _removals(world) == {PULL: "rule"}
    state = _state(world)
    assert (state["pulls_status"], state["pull_documents"], state["documents"]) == ("", 0, 1)
    assert "github://acme/api/issues/1" in world.docs


def test_a_changed_history_field_list_writes_the_issues_again_and_no_pull_request(
    world: _World, hub: FakeGitHub
) -> None:
    """Fails when a pull request's revision carries the history fields, which its document
    does not hold: the full listing the change starts would read every one again."""
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 1, updated=10, node_id="I_1")
    hub.issue(API, 2, updated=11, pull_request=True)
    hub.issue(API, 3, updated=20, node_id="I_3")  # the stamp passes both earlier changes
    _sync()
    options = {**world.sources[0].kind_options, "issue_event_fields": ["status"]}
    world.sources = [dataclasses.replace(world.sources[0], kind_options=options)]
    hub.requests.clear()
    _sync()
    assert sorted(q["number"] for q in hub.event_queries()) == [1, 3]
    assert hub.pull_numbers() == []
    digest = github.revision_digest(world.sources[0].items[0], ("status",))
    assert world.docs[github.address(API, 1)]["metadata"]["source_revision"] == (
        github.revision(at(10), digest)
    )
    assert world.docs[PULL]["metadata"]["source_revision"] == at(11)


def test_a_missing_permission_keeps_the_stored_pull_requests(
    world: _World, hub: FakeGitHub
) -> None:
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 2, updated=11, pull_request=True)
    _sync()
    synced = github.synced_at(_detail(world), PULL)
    assert synced is not None and synced.isoformat() == _state(world)["listed_at"]
    hub.permissions = dict(READ_ONLY)
    _sync()
    assert PULL in world.docs and _removals(world) == {}
    assert _state(world)["pulls_status"] == "missing_permission"
    # The listing passed over the pull requests: their copies are as of the turn before,
    # while the repository's issues are as of this one.
    assert github.synced_at(_detail(world), PULL) == synced
    assert _state(world)["listed_at"] > synced.isoformat()


def test_the_sweep_never_asks_for_a_stored_pull_request(world: _World, hub: FakeGitHub) -> None:
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 1, updated=10)
    hub.issue(API, 2, updated=11, pull_request=True)
    hub.issue(API, 3, updated=12)
    _sync()
    # Neither is listed any more: the sweep asks for the issue alone.
    hub.issues[API] = [i for i in hub.issues[API] if i["number"] == 3]
    _ask_full(world)
    hub.requests.clear()
    _sync()
    assert hub.exist_batches() == [[1]]
    assert PULL in world.docs


def test_the_issues_of_a_repository_named_pull_are_kept_given_their_ids_and_swept(
    world: _World, hub: FakeGitHub
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(NAMED_PULL)])]
    hub.repo(NAMED_PULL)
    hub.issue(NAMED_PULL, 1, updated=10)
    hub.issue(NAMED_PULL, 3, updated=12, node_id="I_3")
    _sync()
    first = github.address(NAMED_PULL, 1)
    detail = _detail(world)
    detail["github_repositories"][NAMED_PULL].pop("ids_status")  # a state an earlier build wrote
    world.states["decks"]["detail"] = json.dumps(detail)
    hub.issue(NAMED_PULL, 1, updated=10, node_id="I_1")
    _sync()
    # Its item does not set `pulls`, and its issues are no pull requests to retire by rule.
    assert _removals(world) == {} and world.docs[first]["metadata"][DOCUMENT_ID_KEY] == "I_1"
    state = _repositories(world)[NAMED_PULL]
    assert (state["documents"], state["pull_documents"], state["ids_status"]) == (2, 0, "ok")
    # No longer listed, issue 1 is asked for by the sweep and retired by its lookup.
    hub.issues[NAMED_PULL] = [i for i in hub.issues[NAMED_PULL] if i["number"] == 3]
    _ask_full(world)
    hub.requests.clear()
    _sync()
    assert hub.exist_batches() == [[1]] and _removals(world) == {first: "lookup"}
    assert github.address(NAMED_PULL, 3) in world.docs


def test_an_issue_stored_without_its_node_id_is_written_again_with_it(
    world: _World, hub: FakeGitHub
) -> None:
    _items(world)
    hub.issue(API, 1, updated=10)
    hub.issue(API, 3, updated=20, node_id="I_3")
    _sync()
    uri = "github://acme/api/issues/1"
    assert DOCUMENT_ID_KEY not in world.docs[uri]["metadata"]
    # A state an earlier build wrote, before documents carried the id.
    detail = _detail(world)
    detail["github_repositories"][API].pop("ids_status")
    world.states["decks"]["detail"] = json.dumps(detail)
    hub.issue(API, 1, updated=10, node_id="I_1")
    world.upserts.clear()
    _sync()
    # The full listing names it at its stored revision; it is fetched again for the id.
    assert set(_upserted(world)) == {uri}
    assert world.docs[uri]["metadata"][DOCUMENT_ID_KEY] == "I_1"
    assert _state(world)["ids_status"] == "ok"
    # Once it holds the id, a listing that names it again writes nothing.
    world.upserts.clear()
    _ask_full(world)
    _sync()
    assert world.upserts == []


def _revalidation_due(world: _World, *uris: str) -> None:
    """The next turn's revalidation pass starts a rotation, and each of `uris` was
    written a month before it runs (`revalidation._now`)."""
    detail = _detail(world)
    detail.pop("revalidate", None)
    world.states["decks"]["detail"] = json.dumps(detail)
    written = (revalidation._now() - timedelta(days=30)).replace(tzinfo=None)
    for uri in uris:
        world.docs[uri]["ingested_at"] = written


def test_an_open_pull_request_is_read_again_for_a_review_its_listing_does_not_show(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 2, updated=11, pull_request=True)
    hub.issue(API, 4, updated=12, pull_request=True, merged=12)
    _sync()
    revision = world.docs[PULL]["metadata"]["source_revision"]
    # A review that leaves the listing's change time as it was.
    hub.review(API, 2, state="CHANGES_REQUESTED", body="The retry needs a bound.", minute=14)
    _revalidation_due(world, PULL, "github://acme/api/pull/4")
    hub.requests.clear()
    world.upserts.clear()
    _sync()
    # The merged one is not read again; the open one is written at its stored revision,
    # read through the installation the turn opened.
    assert hub.pull_numbers() == [2]
    assert [p for p in hub.paths() if p.startswith("/app/installations/")] == [
        f"/app/installations/{INSTALLATION}/access_tokens"
    ]
    assert set(_upserted(world)) == {PULL}
    doc = world.docs[PULL]
    assert "Review (changes requested):\n\nThe retry needs a bound." in doc["content"]
    assert doc["metadata"]["source_revision"] == revision
    last = _detail(world)["revalidate"]["last"]
    assert (last["checked"], last["changed"], last["gone"]) == (1, 1, 0)
    # Read again with nothing changed: nothing is written, nor the registration read for it.
    _revalidation_due(world, PULL)
    world.upserts.clear()
    current, checked = source_sync.require_current, []

    async def require_current(src: Any) -> Any:
        checked.append(src.name)
        return await current(src)

    monkeypatch.setattr(source_sync, "require_current", require_current)
    _sync()
    assert world.upserts == [] and checked == []
    assert _detail(world)["revalidate"]["last"]["checked"] == 1


def test_a_pull_request_github_no_longer_answers_for_is_retired_by_its_complete_pass(
    world: _World, hub: FakeGitHub
) -> None:
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 2, updated=11, pull_request=True)
    _sync()
    del hub.pulls[(API, 2)]
    _revalidation_due(world, PULL)
    _sync()
    last = _detail(world)["revalidate"]["last"]
    assert (last["pass"], last["gone"], last["retired"]) == ("complete", 1, 1)
    assert PULL not in world.docs and _removals(world) == {PULL: "lookup"}


def test_an_installation_that_no_longer_reads_pull_requests_revalidates_none(
    world: _World, hub: FakeGitHub
) -> None:
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 2, updated=11, pull_request=True)
    _sync()
    hub.permissions = dict(READ_ONLY)
    _revalidation_due(world, PULL)
    hub.requests.clear()
    _sync()
    assert hub.pull_numbers() == []
    assert _detail(world)["revalidate"]["last"]["skipped"] == 1


def test_a_repository_the_turn_left_withdrawn_revalidates_none_of_its_pull_requests(
    world: _World, hub: FakeGitHub
) -> None:
    """Fails when the pass reads a repository the turn stopped reading: one that left the
    installation is `withdrawn_pending`, which ends no turn."""
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 2, updated=11, pull_request=True)
    _sync()
    hub.repos[API].installed = False
    _revalidation_due(world, PULL)
    hub.requests.clear()
    _sync()
    assert _state(world)["status"] == "withdrawn_pending"
    assert hub.pull_numbers() == []
    assert _detail(world)["revalidate"]["last"]["skipped"] == 1


def _pulls_due(world: _World, hub: FakeGitHub, *numbers: int) -> list[str]:
    """Open pull requests `numbers` of API, written by a turn, each reviewed since with no
    change to its listing, and due for revalidation: their addresses."""
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    for n in numbers:
        hub.issue(API, n, updated=10 + n, pull_request=True)
    _sync()
    for n in numbers:
        hub.review(API, n, state="COMMENTED", body=f"A note on {n}.", minute=30)
    uris = [github.pull_address(API, n) for n in numbers]
    _revalidation_due(world, *uris)
    hub.requests.clear()
    world.upserts.clear()
    return uris


def _results(monkeypatch: pytest.MonkeyPatch) -> list[RevalidateResult]:
    """What each pass of the github revalidator answers, as it answers it."""
    found: list[RevalidateResult] = []
    revalidate = revalidation_github.GithubChanges.revalidate

    async def recorded(self: Any, *args: Any) -> RevalidateResult:
        found.append(await revalidate(self, *args))
        return found[-1]

    monkeypatch.setattr(revalidation_github.GithubChanges, "revalidate", recorded)
    return found


def _handled(result: RevalidateResult) -> int:
    return result.checked + result.skipped + len(result.gone)


def _after_the_first_read(
    hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch, then: Callable[[], object]
) -> None:
    """`then()` runs once GitHub answered the first pull request's detail query."""
    answer, done = hub.answer, []

    def answered(request: httpx.Request) -> httpx.Response:
        out = answer(request)
        if hub.pull_numbers() and not done:
            done.append(then())
        return out

    monkeypatch.setattr(hub, "answer", answered)


@pytest.mark.parametrize("cut", ["rate_limit", "budget_outage", "deadline"])
def test_a_revalidation_cut_short_counts_the_copies_it_read(
    world: _World,
    hub: FakeGitHub,
    upstream_budgets: FakeBudgets,
    monkeypatch: pytest.MonkeyPatch,
    cut: str,
) -> None:
    first, second = _pulls_due(world, hub, 2, 3)
    results = _results(monkeypatch)
    then: dict[str, Callable[[], object]] = {
        "rate_limit": lambda: hub.queue("/graphql", RATE_LIMITED),
        "budget_outage": lambda: setattr(upstream_budgets, "down", True),
        "deadline": lambda: monkeypatch.setattr(PassBudget, "exhausted", lambda self: True),
    }
    _after_the_first_read(hub, monkeypatch, then[cut])
    _sync()
    [result] = results
    assert result.stopped == ("deadline" if cut == "deadline" else "rate_limited")
    assert (result.checked, result.changed, _handled(result)) == (1, 1, 1)
    assert "A note on 2." in world.docs[first]["content"]
    assert "A note on 3." not in world.docs[second]["content"]
    # The next pass starts at the copy this one did not reach.
    entry = _detail(world)["revalidate"]
    assert (entry["after"], entry["last"]["pass"]) == (first, "partial")


def test_a_held_or_refused_write_is_skipped_and_the_next_copy_is_still_read(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    held, refused, written = _pulls_due(world, hub, 2, 3, 4)
    results = _results(monkeypatch)
    write = native_write.write_native

    async def refusing(src: Any, doc: Any, *args: Any, **kw: Any) -> str:
        if doc.source_uri == held:
            raise ChecksRequiredError(
                [HeldDocument(held, "billing", 2, "missing", 0, 0, 0, "0" * 64)]
            )
        if doc.source_uri == refused:
            raise ValidationError("the document is too large")
        return await write(src, doc, *args, **kw)

    monkeypatch.setattr(native_write, "write_native", refusing)
    _sync()
    [result] = results
    assert (result.checked, result.changed, result.skipped, result.stopped) == (1, 1, 2, "")
    assert _handled(result) == 3 and set(_upserted(world)) == {written}
    detail = _detail(world)
    assert list(detail["checks_held"]) == ["acme/api#2"]
    assert detail["file_waits"]["acme/api#3"][2].startswith("write_refused:")


def test_a_refused_credential_ends_the_pass_with_an_error_and_reports_nothing_gone(
    world: _World, hub: FakeGitHub
) -> None:
    [uri] = _pulls_due(world, hub, 2)
    hub.queue("/graphql", httpx.Response(401, json={"message": "Bad credentials"}))
    _sync()
    last = _detail(world)["revalidate"]["last"]
    assert (last["pass"], last["gone"], last["checked"]) == ("error", 0, 0)
    assert uri in world.docs and _removals(world) == {}


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(403, json={"message": "Resource not accessible by integration"}),
        httpx.Response(
            200,
            json={
                "data": {"repository": None},
                "errors": [{"type": "NOT_FOUND", "path": ["repository"]}],
            },
        ),
        # A server error: the pass asks each page once, so the page is stuck at once.
        httpx.Response(502),
    ],
    ids=["forbidden", "repository_unreadable", "server_error"],
)
def test_a_read_refused_or_failing_is_skipped_never_gone(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch, answer: httpx.Response
) -> None:
    [uri] = _pulls_due(world, hub, 2)
    results = _results(monkeypatch)
    hub.queue("/graphql", answer)
    _sync()
    [result] = results
    assert (result.skipped, result.gone, _handled(result)) == (1, [], 1)
    assert uri in world.docs and _removals(world) == {}


def test_a_pull_request_whose_detail_keeps_failing_waits_unwritten(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    monkeypatch.setattr(page_step, "_sleep", clock.async_sleep)
    monkeypatch.setattr(page_step, "_clock", lambda: time.monotonic() + clock.t)
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 2, updated=11, pull_request=True)
    for _ in range(7):
        hub.queue("/graphql", httpx.Response(503))
    _sync()
    # Asked again smaller down to the floor, then left to wait: a copy with fewer
    # comments would replace the stored one.
    assert hub.pull_numbers() == [2] * 7 and clock.sleeps == [1, 2, 4, 8, 16, 16]
    assert PULL not in world.docs
    assert _detail(world)["file_waits"][github.file_id(API, 2)][2] == "comments_stuck"
    _sync()
    assert PULL in world.docs


def test_an_ignored_commenter_on_a_pull_request_is_counted_in_its_repositorys_line(
    world: _World, hub: FakeGitHub, caplog: pytest.LogCaptureFixture
) -> None:
    _items(world, pulls=True, ignore_comment_authors=["ben"])
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 2, updated=11, pull_request=True)
    hub.comment(API, 2, body="A comment left out.", login="ben", minute=12)
    with caplog.at_level(logging.INFO, logger="loom.knowledge.source_sync"):
        _sync()
    assert "A comment left out." not in world.docs[PULL]["content"]
    [line] = [r.getMessage() for r in caplog.records if f"repository {API}:" in r.getMessage()]
    assert "dropped_ignored_author=1" in line and "pull_written=1" in line


def test_a_rate_limit_defers_the_node_id_backfill_to_the_next_turn(
    world: _World, hub: FakeGitHub, upstream_budgets: FakeBudgets
) -> None:
    _items(world)
    hub.issue(API, 1, updated=10)
    hub.comment(API, 1, body="Seen.", minute=11)
    hub.issue(API, 3, updated=20, node_id="I_3")
    _sync()
    detail = _detail(world)
    detail["github_repositories"][API].pop("ids_status")  # a state an earlier build wrote
    world.states["decks"]["detail"] = json.dumps(detail)
    hub.issue(API, 1, updated=10, node_id="I_1")
    hub.queue("/graphql", RATE_LIMITED)  # the comments of the issue fetched again
    _sync()
    state = _state(world)
    assert (state["status"], state["ids_status"]) == ("rate_limited", "deferred")
    assert DOCUMENT_ID_KEY not in world.docs["github://acme/api/issues/1"]["metadata"]
    upstream_budgets.advance(600)  # past the rate limit's pause
    _sync()
    assert world.docs["github://acme/api/issues/1"]["metadata"][DOCUMENT_ID_KEY] == "I_1"
    assert _state(world)["ids_status"] == "ok"


def _written_by_an_earlier_build(world: _World, n: int, *, updated: int, digest: str = "") -> None:
    """Issue `n` of API as a turn of an earlier build writes it: at its listed revision
    under the ignore lists of `digest`, without its node id."""
    doc = copy.deepcopy(world.docs["github://acme/api/issues/1"])
    revision = github.revision(at(updated), digest)
    doc["metadata"].update(ingested_from=github.file_id(API, n), source_revision=revision)
    doc["metadata"].pop(DOCUMENT_ID_KEY, None)
    world.docs[github.address(API, n)] = doc


def _moved_by_an_earlier_build(world: _World, **cursors: str) -> None:
    """The repository's cursors as a turn of an earlier build leaves them: moved, with the
    record of this build's last turn as it was."""
    detail = _detail(world)
    detail["github_repositories"][API].update(cursors)
    world.states["decks"]["detail"] = json.dumps(detail)


def test_the_changes_a_turn_of_an_earlier_build_listed_are_listed_again(
    world: _World, hub: FakeGitHub
) -> None:
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 1, updated=10, node_id="I_1")
    _sync()
    left = _state(world)["stamp"]
    assert _state(world)["cursors_left"] == {
        "stamp": left,
        "full_since": "",
        "full_listed_at": _state(world)["full_listed_at"],
        "ignore_digest": "",
    }
    # An earlier build's turn wrote issues 3 and 4 without their node ids, passed over
    # pull request 2 and moved the stamp past all three.
    hub.issue(API, 3, updated=21, node_id="I_3")
    hub.issue(API, 2, updated=22, pull_request=True)
    hub.issue(API, 4, updated=31, node_id="I_4")
    _written_by_an_earlier_build(world, 3, updated=21)
    _written_by_an_earlier_build(world, 4, updated=31)
    _moved_by_an_earlier_build(world, stamp="2026-01-01T00:30:00.000Z")
    hub.requests.clear()
    _sync()
    since = [r.url.params.get("since", "") for r in hub.requests if r.url.path.endswith("/issues")]
    assert since[0] == left
    assert PULL in world.docs and hub.pull_numbers() == [2]
    ids = {n: world.docs[github.address(API, n)]["metadata"].get(DOCUMENT_ID_KEY) for n in (3, 4)}
    assert ids == {3: "I_3", 4: "I_4"}
    assert _state(world)["cursors_left"]["stamp"] == _state(world)["stamp"] != left


def test_a_backfill_whose_full_listing_an_earlier_build_ended_lists_whole_again(
    world: _World, hub: FakeGitHub, upstream_budgets: FakeBudgets
) -> None:
    _items(world)
    hub.issue(API, 2, updated=5, pull_request=True)
    hub.issue(API, 3, updated=20)
    _sync()
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.queue("/graphql", RATE_LIMITED)
    _sync()
    assert _state(world)["pulls_status"] == "deferred"
    # An earlier build's turn ended the full listing, passing over the pull request, and
    # left the backfill's status as it was.
    ended = utc_now().isoformat()
    _moved_by_an_earlier_build(
        world, phase="sweep", full_since="", full_listed_at=ended, full_started_at=""
    )
    upstream_budgets.advance(600)  # past the rate limit's pause
    _sync()
    assert PULL in world.docs and _state(world)["pulls_status"] == "ok"


def test_ignore_lists_an_earlier_build_took_up_apply_to_the_stored_pull_requests(
    world: _World, hub: FakeGitHub
) -> None:
    _items(world, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 1, updated=10, node_id="I_1")
    hub.issue(API, 2, updated=11, pull_request=True)
    hub.comment(API, 2, body="A comment from ben.", login="ben", minute=12)
    hub.issue(API, 4, updated=13, pull_request=True, labels=("wontfix",))
    _sync()
    assert "A comment from ben." in world.docs[PULL]["content"]
    # An earlier build's turn took up the new lists: it recorded their digest and listed
    # the repository whole, passing over the pull requests and writing issue 1 again at
    # its new revision without its node id.
    _items(world, pulls=True, ignore_comment_authors=["ben"], ignore_labels=["wontfix"])
    digest = github.revision_digest(world.sources[0].items[0], DEFAULT_FIELDS)
    _written_by_an_earlier_build(world, 1, updated=10, digest=digest)
    ended = utc_now().isoformat()
    _moved_by_an_earlier_build(
        world, ignore_digest=digest, phase="sweep", full_since="", full_listed_at=ended
    )
    _sync()
    assert "A comment from ben." not in world.docs[PULL]["content"]
    assert _removals(world) == {"github://acme/api/pull/4": "rule"}
    assert world.docs[github.address(API, 1)]["metadata"][DOCUMENT_ID_KEY] == "I_1"


def test_issues_an_earlier_build_wrote_again_under_new_ignore_lists_get_their_ids_back(
    world: _World, hub: FakeGitHub
) -> None:
    """The repository reads no pull request and runs no backfill: the change of its lists
    alone lists it whole again."""
    _items(world)
    hub.issue(API, 1, updated=10, node_id="I_1")
    hub.issue(API, 3, updated=20, node_id="I_3")  # the stamp passes issue 1's change
    _sync()
    _items(world, ignore_labels=["wontfix"])
    digest = github.revision_digest(world.sources[0].items[0], DEFAULT_FIELDS)
    _written_by_an_earlier_build(world, 1, updated=10, digest=digest)
    ended = utc_now().isoformat()
    _moved_by_an_earlier_build(
        world, ignore_digest=digest, phase="sweep", full_since="", full_listed_at=ended
    )
    _sync()
    assert world.docs[github.address(API, 1)]["metadata"][DOCUMENT_ID_KEY] == "I_1"


@pytest.mark.parametrize("pulls", [True, False])
def test_a_full_listing_an_earlier_build_ran_runs_again_while_pull_requests_are_read(
    world: _World, hub: FakeGitHub, pulls: bool
) -> None:
    """That listing passed over the pull requests; one of a repository that reads none
    named every issue as this build would."""
    _items(world, pulls=pulls)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 1, updated=10, node_id="I_1")
    _sync()
    _moved_by_an_earlier_build(world, full_listed_at=utc_now().isoformat())
    hub.requests.clear()
    _sync()
    since = [r.url.params.get("since", "") for r in hub.requests if r.url.path.endswith("/issues")]
    assert ("" in since) is pulls


def test_a_pull_request_address_is_its_kind_s() -> None:
    assert github.document_id(PULL, {}) == {"owner": "acme", "repo": "api", "number": "2"}
    entry = {"listed_at": "2026-03-01T00:00:00+00:00"}
    detail = {"github_repositories": {API: entry, NAMED_PULL: entry}}
    # No listing read the repository's pull requests with no backfill under way.
    assert github.synced_at(detail, PULL) is None
    assert github.synced_at(detail, github.address(NAMED_PULL, 2)) == datetime(
        2026, 3, 1, tzinfo=UTC
    )
    entry["pulls_listed_at"] = "2026-02-01T00:00:00+00:00"
    assert github.synced_at(detail, PULL) == datetime(2026, 2, 1, tzinfo=UTC)


def test_a_source_none_of_whose_items_sets_pulls_runs_no_revalidation_pass(
    world: _World, hub: FakeGitHub
) -> None:
    _items(world)
    hub.permissions = dict(READS_PULLS)
    hub.issue(API, 1, updated=10)
    _sync()
    assert "revalidate" not in _detail(world)
    _items(world, pulls=True)
    _sync()
    assert "revalidate" in _detail(world)

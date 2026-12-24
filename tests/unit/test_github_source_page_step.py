"""A `github` source's listing page that fails with a server error or no answer
(server/knowledge/app/source_sync_github.py, `server.clients.page_step`): it is asked again
at smaller sizes, from the same place, before the repository is stuck there; a stuck
repository keeps what the turn read before the page, its stamp at the last whole page and
every stored issue, and the next turn asks the page again. Over the registry, documents and
GitHub API fakes of test_knowledge_source_sync_github; every repository, issue and comment
is made up there, and no pause is waited out."""

from __future__ import annotations

import dataclasses
from collections import Counter
from collections.abc import Callable
from datetime import timedelta

import httpx
import pytest

from server.clients import page_step
from server.core.datetimes import parse_iso_aware
from server.knowledge.app import source_sync
from server.knowledge.domain import sources as domain
from server.knowledge.domain.kinds import github
from server.settings import settings
from tests.unit.clock_fake import ManualClock
from tests.unit.github_issues_fake import FakeGitHub, at
from tests.unit.hold_deferral_fakes import records as records  # the fixture
from tests.unit.test_knowledge_source_sync import _detail, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.test_knowledge_source_sync_github import (
    API,
    _ask_full,
    _item,
    _removals,
    _repositories,
    _sync,
)
from tests.unit.test_knowledge_source_sync_github import hub as hub  # the fixture
from tests.unit.test_knowledge_source_sync_github import key as key  # the fixture
from tests.unit.upstream_budget_fake import FakeBudgets

LISTING = f"/repos/{API}/issues"


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    found = ManualClock()
    monkeypatch.setattr(page_step, "_sleep", found.async_sleep)
    return found


@pytest.fixture
def one(world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    """The source names acme/api alone, and a turn may write every issue of it."""
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 2000)
    return hub


def _issues(hub: FakeGitHub, n: int, *, updated: Callable[[int], int] = lambda k: k) -> None:
    for k in range(1, n + 1):
        hub.issue(API, k, updated=updated(k))


def _failing(
    hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch, fails: Callable[[httpx.Request], bool]
) -> list[httpx.Request]:
    """Every issue listing request `fails` picks answers 502; returns those requests."""
    served, failed = hub.answer, []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/issues") and fails(request):
            hub.requests.append(request)
            failed.append(request)
            return httpx.Response(502)
        return served(request)

    monkeypatch.setattr(hub, "answer", answer)
    return failed


def _nth(n: int) -> Callable[[httpx.Request], bool]:
    """Picks the `n`th issue listing request alone."""
    seen: list[httpx.Request] = []

    def pick(request: httpx.Request) -> bool:
        seen.append(request)
        return len(seen) == n

    return pick


def _listing_requests(hub: FakeGitHub) -> list[httpx.Request]:
    return [r for r in hub.requests if r.url.path.endswith("/issues")]


def _written_once(world: _World, numbers: range) -> None:
    """Every issue of `numbers` was written once, and no other."""
    counts = Counter(inp.source_uri for inp, _ in world.upserts)
    assert counts == Counter(github.address(API, n) for n in numbers)


def _stamp_after(number: int) -> str:
    """The stamp a whole page ending on issue `number` leaves: its change less the skew."""
    newest = parse_iso_aware(at(number))
    assert newest is not None
    return source_sync.stamp_of(newest - timedelta(seconds=source_sync.STAMP_SKEW_S))


def test_a_page_that_fails_answers_smaller_and_the_listing_names_every_issue_once(
    world: _World, one: FakeGitHub, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    _issues(one, 1050)
    failed = _failing(one, monkeypatch, _nth(8))
    result = _sync()
    assert len(failed) == 1 and result.failed == 0
    _written_once(world, range(1, 1051))
    sizes = [r.url.params["per_page"] for r in _listing_requests(one)]
    # The eighth page failed at 100 and answered at 50; the listing keeps that size.
    assert sizes[:9] == ["100"] * 8 + ["50"] and set(sizes[9:]) == {"50"}
    assert _listing_requests(one)[8].url.params["since"] == failed[0].url.params["since"]
    state = _repositories(world)[API]
    assert state["status"] == "ok" and "stuck" not in state and state["listed_at"]
    assert clock.sleeps == [1]


def test_a_page_number_link_asked_smaller_starts_after_the_issues_already_read(
    world: _World, one: FakeGitHub, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    # Every issue changed in one second: the listing follows the next links, by number.
    monkeypatch.setattr(one, "numbered", True)
    _issues(one, 250, updated=lambda k: 10)
    monkeypatch.setattr(settings, "knowledge_page_size_floor", 12)
    linked = f"/repositories/{one.repos[API].repo_id}/issues"

    def from_the_101st(request: httpx.Request) -> bool:
        # Each page larger than the floor that holds the 101st issue fails.
        size = int(request.url.params["per_page"])
        start = (int(request.url.params.get("page", "1")) - 1) * size
        return request.url.path == linked and start <= 100 < start + size and size > 12

    failed = _failing(one, monkeypatch, from_the_101st)
    _sync()
    asked = [(r.url.params["page"], r.url.params["per_page"]) for r in failed]
    assert asked == [("2", "100"), ("3", "50"), ("5", "25")]
    # The page of 12 holding the 101st issue is the ninth, whose first four were read on
    # the first page.
    retried = next(r for r in _listing_requests(one) if r.url.params.get("per_page") == "12")
    assert (retried.url.path, retried.url.params["page"]) == (linked, "9")
    assert {r.url.host for r in one.requests} == {"api.github.com"}
    _written_once(world, range(1, 251))
    assert _repositories(world)[API]["status"] == "ok"


def test_a_cursor_link_asked_smaller_sends_the_same_cursor(
    world: _World, one: FakeGitHub, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    _issues(one, 250, updated=lambda k: 10)
    linked = f"/repositories/{one.repos[API].repo_id}/issues"
    failed = _failing(
        one,
        monkeypatch,
        lambda r: r.url.path == linked and r.url.params["per_page"] == "100",
    )
    _sync()
    [first] = failed
    retried = _listing_requests(one)[_listing_requests(one).index(first) + 1]
    assert retried.url.params["after"] == first.url.params["after"] == "100"
    assert retried.url.params["per_page"] == "50"
    assert (retried.url.host, retried.url.path) == ("api.github.com", linked)
    _written_once(world, range(1, 251))


def test_a_page_that_keeps_failing_is_stuck_and_the_next_turn_resumes_from_the_stamp(
    world: _World, one: FakeGitHub, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    _issues(one, 1050)
    answered: list[httpx.Request] = []
    down = [True]

    def fails(request: httpx.Request) -> bool:
        if down[0] and len(answered) >= 7:
            return True
        answered.append(request)
        return False

    failed = _failing(one, monkeypatch, fails)
    result = _sync()
    assert [r.url.params["per_page"] for r in failed] == ["100", "50", "25", "12", "6", "3", "1"]
    assert clock.sleeps == [1, 2, 4, 8, 16, 16]
    # Seven pages, each after the first starting at the issue the one before ended on.
    newest = 100 + 6 * 99
    _written_once(world, range(1, newest + 1))
    detail = _detail(world)
    assert detail["error"] == (f"listing_stuck: {API} page 8 at size 1 after 7 tries (http_502)")
    assert result.failed == 1 and detail["no_access"] == [API]
    state = _repositories(world)[API]
    assert (state["status"], state["status_reason"]) == ("no_access", "http_502")
    assert state["stamp"] == _stamp_after(newest) and "listed_at" not in state
    stuck = state["stuck"]
    assert (stuck["page"], stuck["size"], stuck["tries"], stuck["status"]) == (8, 1, 7, 502)
    [shown] = domain.sync_of(world.states["decks"]["detail"])["repositories"]
    assert shown["stuck_since"] == stuck["at"]
    assert (shown["stuck_page"], shown["stuck_size"]) == (8, 1)
    assert _removals(world) == {}
    # Still failing: the stuck time is the first turn's.
    world.upserts.clear()
    one.requests.clear()
    _sync()
    assert _repositories(world)[API]["stuck"]["at"] == stuck["at"]
    assert _listing_requests(one)[0].url.params["since"] == state["stamp"]
    assert world.upserts == []
    # Once it answers, the next turn starts from the stamp and reaches the end.
    down[0] = False
    one.requests.clear()
    _sync()
    assert _listing_requests(one)[0].url.params["since"] == state["stamp"]
    assert {inp.source_uri for inp, _ in world.upserts} >= {
        github.address(API, n) for n in range(newest + 1, 1051)
    }
    state = _repositories(world)[API]
    assert state["status"] == "ok" and "stuck" not in state and state["listed_at"]
    [shown] = domain.sync_of(world.states["decks"]["detail"])["repositories"]
    assert (shown["stuck_since"], shown["stuck_page"], shown["stuck_size"]) == ("", 0, 0)


def test_a_stuck_full_listing_retires_nothing_and_counts_no_full_listing(
    world: _World, one: FakeGitHub, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    _issues(one, 5)
    _sync()
    before = dict(_repositories(world)[API])
    assert before["full_listed_at"]
    # Two issues are gone upstream; a full listing would sweep and retire them.
    one.issues[API] = [i for i in one.issues[API] if i["number"] > 2]
    _ask_full(world)
    one.requests.clear()
    # The listing of changes passes; the full listing, from the first issue, fails.
    _failing(one, monkeypatch, lambda r: "since" not in r.url.params)
    _sync()
    state = _repositories(world)[API]
    assert state["status"] == "no_access" and state["stuck"]["page"] == 1
    assert state["full_listed_at"] == before["full_listed_at"]
    assert state.get("withdrawn_listings") == before.get("withdrawn_listings")
    assert state["phase"] == "list"
    assert one.exist_batches() == [] and one.lookups() == []
    assert _removals(world) == {} and len(world.docs) == 5


def test_a_stuck_comment_page_leaves_the_copy_with_more_comments_as_it_is(
    world: _World, one: FakeGitHub, clock: ManualClock
) -> None:
    one.issue(API, 1, updated=10)
    for n in range(3):
        one.comment(API, 1, body=f"Comment {n}.", minute=n)
    _sync()
    address = github.address(API, 1)
    stored = dict(world.docs[address]["metadata"])
    [(written, _)] = world.upserts
    assert "Comment 2." in written.content
    world.upserts.clear()
    # The issue changes, and its comment pages keep failing.
    one.issue(API, 1, updated=20, labels=("bug",))
    for _ in range(7):
        one.queue("/graphql", httpx.Response(503))
    _sync()
    assert world.upserts == []
    assert world.docs[address]["metadata"] == stored
    assert stored["source_revision"] == at(10)
    detail = _detail(world)
    assert detail["file_waits"][github.file_id(API, 1)][2] == "comments_stuck"
    # The stamp stays below the issue's change, so the next listing names it again.
    state = _repositories(world)[API]
    assert state["status"] == "ok" and "stuck" not in state
    assert state["stamp"] < at(20).replace("Z", ".000Z")
    _sync()
    assert "Comment 2." in world.upserts[0][0].content


def test_a_budget_refusal_during_a_retry_ends_the_turn_rate_limited(
    world: _World, one: FakeGitHub, monkeypatch: pytest.MonkeyPatch, upstream_budgets: FakeBudgets
) -> None:
    _issues(one, 3)

    def pause_rest(request: httpx.Request) -> bool:
        for k, row in list(upstream_budgets.rows.items()):
            if k.method_class == "rest":
                upstream_budgets.rows[k] = dataclasses.replace(
                    row, paused_until=upstream_budgets.now + 600
                )
        return True

    failed = _failing(one, monkeypatch, pause_rest)
    _sync()
    assert len(failed) == 1
    detail = _detail(world)
    state = _repositories(world)[API]
    assert detail["status"] == "rate_limited" and state["status"] == "rate_limited"
    assert "stuck" not in state and world.upserts == []


def test_a_refusal_is_not_asked_again_smaller(
    world: _World, one: FakeGitHub, clock: ManualClock
) -> None:
    _issues(one, 3)
    one.queue(LISTING, httpx.Response(403, json={"message": "Forbidden"}))
    _sync()
    assert len(_listing_requests(one)) == 1 and clock.sleeps == []
    state = _repositories(world)[API]
    assert (state["status"], state["status_reason"]) == ("no_access", "http_403")
    assert "stuck" not in state


def test_a_next_link_elsewhere_fails_its_page_and_is_never_asked(
    world: _World, one: FakeGitHub, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    _issues(one, 3, updated=lambda k: 10)
    served = one.answer

    def elsewhere(request: httpx.Request) -> httpx.Response:
        answer = served(request)
        if request.url.path == LISTING:
            link = '<https://api.example.com/repositories/1000/issues?after=3>; rel="next"'
            return httpx.Response(200, json=answer.json(), headers={"link": link})
        return answer

    monkeypatch.setattr(one, "answer", elsewhere)
    _sync()
    assert {r.url.host for r in one.requests} == {"api.github.com"}
    assert len(_listing_requests(one)) == 1 and clock.sleeps == []
    state = _repositories(world)[API]
    assert (state["status"], state["status_reason"]) == ("no_access", "bad_answer")

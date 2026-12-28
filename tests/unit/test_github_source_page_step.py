"""A `github` source's listing page that fails with a server error, no answer or a body that is
not JSON (server/knowledge/app/source_sync_github.py, `server.clients.page_step`): it is
asked again at smaller sizes, from the same place, before the repository is stuck there; a
stuck repository keeps what the turn read before the page, its stamp at the last whole page
and every stored issue, and the next turn asks the page again. Over the registry, documents
and GitHub API fakes of test_knowledge_source_sync_github; every repository, issue and
comment is made up there, and no pause is waited out: the pauses move a manual clock that
`page_step` reads on top of the pass's own."""

from __future__ import annotations

import dataclasses
import time
from collections import Counter
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest

from server.clients import github_issues, page_step
from server.code.app.index.pass_budget import PassBudget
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
    WEB,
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
    monkeypatch.setattr(page_step, "_clock", lambda: time.monotonic() + found.t)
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


def _no_history(world: _World) -> None:
    """The source reads no history, so an issue with no comment costs no GraphQL query and
    a listing of a thousand of them stays within the GraphQL budget."""
    world.sources = [dataclasses.replace(world.sources[0], kind_options={"issue_event_fields": []})]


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
    _no_history(world)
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


def test_a_page_answered_200_with_a_body_not_json_is_asked_again_and_written_in_the_turn(
    world: _World, one: FakeGitHub, clock: ManualClock
) -> None:
    """Fails when a listing page GitHub answers 200 with a body that is not JSON (an error
    page served under load) leaves the repository `no_access` until the next turn: the
    page is asked again smaller after one pause, and its issues are written in this one."""
    _issues(one, 3)
    one.queue(LISTING, httpx.Response(200, text="<html>busy</html>"))
    result = _sync()
    assert result.failed == 0
    _written_once(world, range(1, 4))
    assert [r.url.params["per_page"] for r in _listing_requests(one)] == ["100", "50"]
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
    _no_history(world)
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
    assert (stuck["size"], stuck["tries"], stuck["reason"]) == (1, 7, "http_502")
    [shown] = domain.sync_of(world.states["decks"]["detail"])["repositories"]
    assert (shown["stuck_since"], shown["stuck_size"]) == (stuck["at"], 1)
    assert _removals(world) == {}
    # Still failing: the listing starts with the stuck page, and the stuck time is the
    # first turn's.
    world.upserts.clear()
    one.requests.clear()
    _sync()
    assert _repositories(world)[API]["stuck"] == stuck
    assert _listing_requests(one)[0].url.params["since"] == state["stamp"]
    assert (
        _detail(world)["error"] == f"listing_stuck: {API} page 1 at size 1 after 7 tries (http_502)"
    )
    assert world.upserts == []
    [shown] = domain.sync_of(world.states["decks"]["detail"])["repositories"]
    assert (shown["stuck_since"], shown["stuck_size"]) == (stuck["at"], 1)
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
    assert (shown["stuck_since"], shown["stuck_size"]) == ("", 0)


def test_a_page_whose_tries_would_outlast_the_pass_is_stuck_when_the_pass_stops_starting(
    world: _World, one: FakeGitHub, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    # The pass starts no work after 135 s, and every try times out after 15 s.
    monkeypatch.setattr(settings, "knowledge_source_sync_max_pass_seconds", 180)
    monkeypatch.setattr(settings, "knowledge_page_retries", 10)
    _issues(one, 3)

    def times_out(request: httpx.Request) -> bool:
        clock.advance(github_issues.REQUEST_TIMEOUT_S)
        return True

    failed = _failing(one, monkeypatch, times_out)
    _sync()
    # The tries start at 0, 16, 33, 52, 75 and 106 s; a seventh would start past 135 s.
    assert [r.url.params["per_page"] for r in failed] == ["100", "50", "25", "12", "6", "3"]
    assert clock.sleeps == [1, 2, 4, 8, 16]
    state = _repositories(world)[API]
    assert (state["stuck"]["size"], state["stuck"]["tries"]) == (3, 6)
    assert _detail(world)["error"].startswith(f"listing_stuck: {API} page 1 at size 3")


def _stuck_once(world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A turn leaves acme/api stuck at its first page; its `stuck` record."""
    monkeypatch.setattr(settings, "knowledge_page_retries", 0)
    _issues(hub, 3)
    hub.queue(LISTING, httpx.Response(502))
    _sync()
    stuck = _repositories(world)[API]["stuck"]
    hub.requests.clear()
    return stuck


@pytest.mark.parametrize("change", ["private_unattested", "withdrawn", "http_403"])
def test_a_stuck_repository_the_turn_skips_or_refuses_is_no_longer_stuck(
    world: _World, one: FakeGitHub, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    _stuck_once(world, one, monkeypatch)
    if change == "private_unattested":
        one.repos[API].private = True
    elif change == "withdrawn":
        one.repos[API].installed = False
    else:
        one.queue(LISTING, httpx.Response(403, json={"message": "Forbidden"}))
    _sync()
    state = _repositories(world)[API]
    assert "stuck" not in state and state["status_reason"] == change
    [shown] = domain.sync_of(world.states["decks"]["detail"])["repositories"]
    assert (shown["stuck_since"], shown["stuck_size"]) == ("", 0)


@pytest.mark.parametrize("cut", ["pass_bound", "rate_limit"])
def test_a_turn_cut_before_a_stuck_repository_s_listing_keeps_it_stuck(
    world: _World, one: FakeGitHub, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    stuck = _stuck_once(world, one, monkeypatch)
    if cut == "pass_bound":
        # The pass stops starting work once the installation's list is read.
        listed = "/installation/repositories"
        monkeypatch.setattr(PassBudget, "exhausted", lambda self: listed in one.paths())
    else:
        limit = {"x-ratelimit-remaining": "0", "retry-after": "120"}
        one.queue(LISTING, httpx.Response(403, headers=limit))
    _sync()
    assert _repositories(world)[API]["stuck"] == stuck
    assert len(_listing_requests(one)) == (0 if cut == "pass_bound" else 1)


def test_a_stuck_page_that_answers_ends_the_stuck_state_though_the_turn_is_cut_after_it(
    world: _World, one: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _stuck_once(world, one, monkeypatch)
    assert first["listing"] == "stamp"
    # The stuck page answers, and the turn's document bound ends the listing after it.
    one.page_size = 2
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 2)
    _sync()
    state = _repositories(world)[API]
    assert state["status"] == "ok" and "stuck" not in state
    assert len(_listing_requests(one)) == 1 and len(world.upserts) == 2
    # A page stuck later is stuck since then, not since the first turn.
    one.queue(LISTING, httpx.Response(502))
    _sync()
    assert _repositories(world)[API]["stuck"]["at"] > first["at"]


@pytest.mark.parametrize(
    ("status", "reason", "shown"),
    [
        ("no_access", "http_502", ("2026-12-14T08:00:00+00:00", 3)),
        # An older build keeps a record it does not write past a status of its own.
        ("no_access", "http_403", ("", 0)),
        ("no_access", "private_unattested", ("", 0)),
        ("rate_limited", "", ("", 0)),
    ],
)
def test_a_stuck_record_is_shown_only_while_it_says_why_the_repository_is_no_access(
    status: str, reason: str, shown: tuple[str, int]
) -> None:
    stuck = {"at": "2026-12-14T08:00:00+00:00", "size": 3, "tries": 7, "reason": "http_502"}
    entry = {"status": status, "status_reason": reason, "stuck": stuck}
    [row] = domain.repositories_shown({"github_repositories": {API: entry}})
    assert (row["stuck_since"], row["stuck_size"]) == shown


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
    assert state["status"] == "no_access" and state["stuck"]["reason"] == "http_502"
    assert state["full_listed_at"] == before["full_listed_at"]
    assert state.get("withdrawn_listings") == before.get("withdrawn_listings")
    assert state["phase"] == "list"
    assert one.exist_batches() == [] and one.lookups() == []
    assert _removals(world) == {} and len(world.docs) == 5
    # Still failing: the listing of changes answers, which says nothing of the full
    # listing's page, so the stuck time stays the first turn's.
    stuck = state["stuck"]
    assert stuck["listing"] == "full_since"
    _sync()
    assert _repositories(world)[API]["stuck"] == stuck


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


def test_once_a_listing_page_is_stuck_the_turn_asks_each_later_page_once(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    for repo in (API, WEB):
        hub.issue(repo, 1, updated=1)
    hub.comment(WEB, 1, body="Seen.")
    # acme/api's listing keeps failing; acme/web's answers, and its issue's comments fail.
    _failing(hub, monkeypatch, lambda r: API in r.url.path)
    for _ in range(7):
        hub.queue("/graphql", httpx.Response(503))
    _sync()
    assert len(_listing_requests(hub)) == 7 + 1 and clock.sleeps == [1, 2, 4, 8, 16, 16]
    assert hub.graphql_numbers() == [1]
    states = _repositories(world)
    assert states[API]["stuck"]["tries"] == 7 and "stuck" not in states[WEB]
    assert _detail(world)["file_waits"][github.file_id(WEB, 1)][2] == "comments_stuck"
    assert world.upserts == []


def test_a_turn_that_read_every_repository_starts_the_next_after_the_first_one_stuck(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    for repo in (API, WEB):
        hub.issue(repo, 1, updated=1)
    # acme/api's listing keeps failing; acme/web's fails at a full page and answers at half.
    _failing(hub, monkeypatch, lambda r: API in r.url.path or r.url.params["per_page"] == "100")
    _sync()
    states = _repositories(world)
    # After acme/api's stuck page, acme/web's was asked once.
    assert states[API]["stuck"]["tries"] == 7 and states[WEB]["stuck"]["tries"] == 1
    assert _detail(world)["github_next"] == WEB
    _sync()
    # acme/web leads the next turn and steps down; acme/api, read last, is stuck still.
    states = _repositories(world)
    assert states[WEB]["status"] == "ok" and "stuck" not in states[WEB]
    assert "stuck" in states[API] and _detail(world)["github_next"] == WEB
    assert github.address(WEB, 1) in world.docs


def test_once_a_comment_page_is_stuck_the_turn_asks_each_later_page_once(
    world: _World, one: FakeGitHub, clock: ManualClock
) -> None:
    for n in (1, 2):
        one.issue(API, n, updated=n)
        one.comment(API, n, body=f"Comment on {n}.")
    for _ in range(14):
        one.queue("/graphql", httpx.Response(503))
    _sync()
    # The first issue's page steps down to the floor; the second issue's is asked once.
    assert one.graphql_numbers() == [1] * 7 + [2] and clock.sleeps == [1, 2, 4, 8, 16, 16]
    waits = _detail(world)["file_waits"]
    assert [waits[github.file_id(API, n)][2] for n in (1, 2)] == ["comments_stuck"] * 2
    assert world.upserts == []


def test_a_comment_page_that_answers_only_smaller_leaves_out_no_comment(
    world: _World, one: FakeGitHub, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    # Two pages of 100 hold every comment of the issue.
    monkeypatch.setattr(github_issues, "MAX_COMMENT_PAGES", 2)
    one.issue(API, 1, updated=10)
    for n in range(200):
        one.comment(API, 1, body=f"Comment {n}.", minute=n)
    _sync()
    world.upserts.clear()
    # The issue changes, and its newest comment page answers only at 3.
    one.issue(API, 1, updated=20, labels=("bug",))
    for _ in range(5):
        one.queue("/graphql", httpx.Response(502))
    _sync()
    [(written, _)] = world.upserts
    assert all(f"Comment {n}." in written.content for n in range(200))
    assert world.docs[github.address(API, 1)]["metadata"]["source_revision"] == at(20)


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

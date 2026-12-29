"""A `github` source's sync turn (server/knowledge/app/source_sync_github.py) runs its board
step after its repositories, with the repositories known inside the installation and
whether the installation's list it read was whole, and keeps the step's flag of whether the
board state holds anything in its sync state; a repository whose read failed on the turn
is still inside, one withdrawn from the installation is not, a turn that read the list
only as far as the source's own repositories says so, a turn a rate limit ended runs
no board step, and a board step that fails is noted while the turn's repository state
stands. Each board the items select is a container of the source beside its
repositories: a turn that ends before its board step keeps the board's entry, and the
first turn after no item selects it drops it. Over the world and GitHub API of
test_knowledge_source_sync_github; every repository and board is made up here."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.knowledge.app import github_boards
from server.knowledge.domain.kinds import github_boards as boards_kind
from tests.unit.github_issues_fake import FakeGitHub
from tests.unit.test_knowledge_source_sync import _detail, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.test_knowledge_source_sync_github import (
    API,
    WEB,
    _containers,
    _item,
    _repositories,
    _sync,
)
from tests.unit.test_knowledge_source_sync_github import hub as hub  # the fixture
from tests.unit.test_knowledge_source_sync_github import key as key  # the fixture
from tests.unit.test_knowledge_source_sync_github import (  # the fixture
    stuck_at_once as stuck_at_once,
)


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch) -> list[frozenset[str]]:
    """The repositories inside the installation that each board step was called with;
    each step sets the flag of a held board state."""
    called: list[frozenset[str]] = []

    async def step(
        src: Any, inst: Any, inside: frozenset[str], detail: Any, run: Any, result: Any, **_: Any
    ) -> None:
        called.append(inside)
        result.kind_state[github_boards.HELD] = True

    monkeypatch.setattr(github_boards, "step", step)
    return called


@pytest.fixture
def complete(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Whether each board step was told the installation's list it read was whole."""
    called: list[bool] = []

    async def step(*_: Any, complete: bool) -> None:
        called.append(complete)

    monkeypatch.setattr(github_boards, "step", step)
    return called


def test_the_turn_steps_with_the_repositories_inside_the_installation(
    world: _World, hub: FakeGitHub, steps: list[frozenset[str]]
) -> None:
    hub.issue(API, 1, updated=10)
    _sync()
    assert steps == [frozenset({API, WEB})]
    assert _detail(world)[github_boards.HELD] is True


def test_a_repository_whose_read_failed_stays_inside_and_a_withdrawn_one_does_not(
    world: _World, hub: FakeGitHub, steps: list[frozenset[str]]
) -> None:
    hub.repo("acme/open", installed=False)
    src = world.sources[0]
    world.sources = [dataclasses.replace(src, items=[*src.items, _item("acme/open")])]
    _sync()
    assert steps == [frozenset({API, WEB, "acme/open"})]
    # The public repository's listing fails, and the installation no longer lists WEB.
    hub.queue("/repos/acme/open/issues", httpx.Response(502))
    hub.repos[WEB].installed = False
    _sync()
    states = _repositories(world)
    assert states["acme/open"]["status"] == "no_access"
    assert states[WEB]["status"] == "withdrawn_pending"
    assert steps[-1] == frozenset({API, "acme/open"})


def test_a_turn_that_read_part_of_the_installations_list_says_so(
    world: _World, hub: FakeGitHub, complete: list[bool]
) -> None:
    """The first turn reads the installation's list whole; the next stops once it named the
    source's own repositories, a page before a third, unheld one."""
    hub.repo("acme/zeta")
    hub.repo_page_size = 1
    _sync()
    _sync()
    assert complete == [True, False]


def test_a_turn_a_rate_limit_ended_runs_no_board_step(
    world: _World, hub: FakeGitHub, steps: list[frozenset[str]]
) -> None:
    hub.issue(API, 1, updated=10)
    hub.queue(
        f"/repos/{API}/issues",
        httpx.Response(403, headers={"x-ratelimit-remaining": "0", "retry-after": "120"}),
    )
    _sync()
    assert _detail(world)["status"] == "rate_limited"
    assert steps == []


def test_a_board_step_that_fails_leaves_the_turns_repository_state(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store error in the board step fails no turn: the repositories' cursors the turn
    moved are kept, so the next turn does not list them again from the old stamps."""

    async def step(*_: Any, **__: Any) -> None:
        raise ConnectionError("store unavailable")

    monkeypatch.setattr(github_boards, "step", step)
    hub.issue(API, 1, updated=10)
    done = _sync()
    detail = _detail(world)
    assert done.failed == 0 and detail["status"] == "ok"
    assert _repositories(world)[API]["stamp"]
    assert "boards: ConnectionError" in detail["error"]


@pytest.mark.parametrize("then", ["rate_limited", "deselected"])
def test_a_selected_board_is_a_container_until_no_item_selects_it(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch, then: str
) -> None:
    """The board step records each selected board as a container; a turn a rate limit
    ended before that step keeps the board's entry as stored, and a turn after its
    deselection drops it. Fails when the turn names only its repositories as the source's
    containers, which drops every board's entry at every turn."""
    synced = datetime.now(UTC).replace(microsecond=0).isoformat()

    async def step(
        src: Any, inst: Any, inside: Any, detail: Any, run: Any, result: Any, **_: Any
    ) -> None:
        for b in boards_kind.selected(src.items):
            result.container(
                boards_kind.container_id(b),
                name=boards_kind.container_name(b),
                health="ok",
                synced_through=synced,
                marks_turn=False,
            )

    monkeypatch.setattr(github_boards, "step", step)
    src = world.sources[0]
    world.sources = [dataclasses.replace(src, items=[_item(API, boards=[7]), _item(WEB)])]
    hub.issue(API, 1, updated=10)
    _sync()
    assert _containers(world)["board:acme/7"]["synced_through"] == synced
    if then == "rate_limited":
        hub.queue(
            f"/repos/{API}/issues",
            httpx.Response(403, headers={"x-ratelimit-remaining": "0", "retry-after": "120"}),
        )
        _sync()
        assert _detail(world)["status"] == "rate_limited"
        assert _containers(world)["board:acme/7"]["synced_through"] == synced
    else:
        world.sources = [dataclasses.replace(src, items=[_item(API), _item(WEB)])]
        _sync()
        assert set(_containers(world)) == {API, WEB}

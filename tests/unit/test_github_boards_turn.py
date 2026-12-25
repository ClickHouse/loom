"""A `github` source's sync turn (server/knowledge/app/source_sync_github.py) runs its board
step after its repositories, with the repositories the installation reads, and keeps the
step's flag of whether the board state holds anything in its sync state; a turn a rate
limit ended runs no board step. Over the world and GitHub API of
test_knowledge_source_sync_github; every repository is made up here."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from server.knowledge.app import github_boards
from tests.unit.github_issues_fake import FakeGitHub
from tests.unit.test_knowledge_source_sync import _detail, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.test_knowledge_source_sync_github import API, WEB, _sync
from tests.unit.test_knowledge_source_sync_github import hub as hub  # the fixture
from tests.unit.test_knowledge_source_sync_github import key as key  # the fixture


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch) -> list[frozenset[str]]:
    """The installed repositories each board step was called with; each step sets the
    flag of a held board state."""
    called: list[frozenset[str]] = []

    async def step(
        src: Any, inst: Any, installed: frozenset[str], detail: Any, run: Any, result: Any
    ) -> None:
        called.append(installed)
        result.kind_state[github_boards.HELD] = True

    monkeypatch.setattr(github_boards, "step", step)
    return called


def test_the_turn_steps_with_the_repositories_the_installation_reads(
    world: _World, hub: FakeGitHub, steps: list[frozenset[str]]
) -> None:
    hub.issue(API, 1, updated=10)
    _sync()
    assert steps == [frozenset({API, WEB})]
    assert _detail(world)[github_boards.HELD] is True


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

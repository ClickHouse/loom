"""The one-time step of an entry whose stored history is another repository's
(`server.code.app.pr_history_source`): when it runs, what it waits for, and that its record
is the last write. What it deletes and keeps on a real store is
tests/integration/test_pr_history_source.py."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app import person_rows
from server.code.app import pr_history_source as step
from server.code.app.index.entry_lock import EntryLockLost
from server.code.store.index import CodeRepo
from server.core import leases
from server.memory.app import speaker_decisions
from tests.unit.claims_fake import HeldLease, held_leases
from tests.unit.code_fixtures import repo_config

MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
FORK = "https://github.com/fork/app.git"


class _CH:
    """A store that holds a row in every history table and the state it is given."""

    def __init__(self, **state: str) -> None:
        self.state, self.writes = state, []
        self.on_delete: Any = lambda: None

    async def query_one(self, sql: str, params: dict[str, Any], **_: Any) -> Any:
        if "count()" in sql:
            return {"n": 1}
        if "state_value" in sql:
            value = self.state.get(params["key"])
            return None if value is None else {"state_value": value}
        return {"v": 1}

    async def execute(self, sql: str, params: Any = None, **_: Any) -> None:
        self.writes.append(sql.split()[2])
        self.on_delete()

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.writes += [(r["state_key"], r["state_value"]) for r in rows]


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    ready = AsyncMock(return_value=True)
    monkeypatch.setattr(step.machines, "fleet_at", ready)
    monkeypatch.setattr(step, "get_client", lambda: None)
    monkeypatch.setattr(speaker_decisions, "name_authors", AsyncMock(return_value=True))
    return ready


def _entry(name: str = "org/app", remote: str = FORK, **k: Any) -> Any:
    return repo_config(repo=name, git_remote=remote, **k)


DELETED = [
    "loom.code_pr_history",
    "loom.code_gh_items",
    "loom.code_pr_reviews",
    "loom.code_pr_decision_reads",
    "loom.code_review_briefs",
    "loom.code_backport_gaps",
    "loom.code_index_state",
]
RECORD = ("pr_history_source", "fork/app")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cfg", "recorded", "runs"),
    [
        (_entry(), "", True),
        (_entry(), "fork/app", False),
        (_entry(), "Fork/App", False),
        (_entry("Fork/App"), "", False),
        (_entry("org/app", ""), "", False),
        # A configuration edit moved the remote after the record, or back to the name.
        (_entry(), "team/app", True),
        (_entry("fork/app"), "team/app", True),
        # Always read from the remote or the mirror.
        (_entry("a/b", "https://git.example.com/fork/app.git", forge="forgejo"), "", False),
        (_entry("a/b", "https://git.example.com/fork/app.git", forge="git"), "", False),
    ],
)
async def test_the_step_runs_for_another_repositorys_history_alone(
    monkeypatch: pytest.MonkeyPatch, fleet: AsyncMock, cfg: Any, recorded: str, runs: bool
) -> None:
    held_leases(monkeypatch)
    ch = _CH(**({"pr_history_source": recorded} if recorded else {}))
    assert await step.settle(cfg, CodeRepo(ch)) == ""
    assert ch.writes == ([*DELETED, RECORD] if runs else [])
    assert fleet.await_count == int(runs)  # no other entry asks about the fleet
    if runs:
        assert fleet.await_args.args[1] == step.PR_HISTORY_SOURCE_MIGRATION


@pytest.mark.asyncio
async def test_the_step_waits_for_older_servers(fleet: AsyncMock) -> None:
    fleet.return_value = False
    ch = _CH()
    waits = await step.settle(_entry(), CodeRepo(ch))
    assert "fork/app" in waits and "once every live Loom server runs this version" in waits
    assert ch.writes == []


@pytest.mark.asyncio
async def test_a_lost_lease_writes_no_record(
    monkeypatch: pytest.MonkeyPatch, fleet: AsyncMock
) -> None:
    taken = held_leases(monkeypatch)
    ch = _CH()

    def lose() -> None:
        if ch.writes[-1] == DELETED[-1]:  # the last delete landed
            taken[0].lost = True

    ch.on_delete = lose
    with pytest.raises(EntryLockLost):
        await step.settle(_entry(), CodeRepo(ch))
    assert ch.writes == DELETED


@pytest.mark.asyncio
async def test_a_process_that_waited_for_another_ones_step_deletes_nothing(
    monkeypatch: pytest.MonkeyPatch, fleet: AsyncMock
) -> None:
    ch = _CH()

    async def take(name: str, **_: Any) -> HeldLease:
        ch.state["pr_history_source"] = "fork/app"  # finished before this one got the lease
        return HeldLease(name)

    monkeypatch.setattr(leases, "take", take)
    assert await step.settle(_entry(), CodeRepo(ch)) == ""
    assert ch.writes == []


@pytest.mark.asyncio
async def test_a_step_another_process_runs_is_left_to_it(
    monkeypatch: pytest.MonkeyPatch, fleet: AsyncMock
) -> None:
    monkeypatch.setattr(leases, "take", AsyncMock(return_value=None))
    ch = _CH()
    assert "another process" in await step.settle(_entry(), CodeRepo(ch))
    assert ch.writes == []


@pytest.mark.asyncio
async def test_nothing_is_deleted_while_a_decision_waits_for_its_author(
    monkeypatch: pytest.MonkeyPatch, fleet: AsyncMock
) -> None:
    held_leases(monkeypatch)
    named = AsyncMock(return_value=False)
    monkeypatch.setattr(speaker_decisions, "name_authors", named)
    ch, cfg = _CH(), _entry()
    assert "not read" in await step.settle(cfg, CodeRepo(ch))
    assert ch.writes == []
    # The rows are org/app's, and after a rollback fork/app's too.
    assert named.await_args.args[:3] == (
        cfg.org,
        cfg.namespace,
        {"github.com/org/app", "github.com/fork/app"},
    )


@pytest.mark.asyncio
async def test_the_citations_follow_the_repository_the_history_was_read_from() -> None:
    async def cited(cfg: Any, **state: str) -> str:
        return await step.cited_repository(cfg, CodeRepo(_CH(**state)))

    assert await cited(_entry("Org/App", "https://github.com/org/app.git")) == "github.com/org/app"
    assert await cited(_entry()) == "github.com/org/app"
    assert await cited(_entry(), pr_history_source="fork/app") == "github.com/fork/app"
    assert await cited(_entry(), pr_history_source="team/app") == "github.com/team/app"


@pytest.mark.asyncio
async def test_the_stored_rows_are_the_repositorys_that_supplied_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The entry's name until the step has run, then the remote its record names."""
    cfg, ch = _entry(), _CH()
    monkeypatch.setattr(person_rows, "configured_repos", lambda: [cfg])
    monkeypatch.setattr(person_rows, "CodeRepo", lambda: CodeRepo(ch))
    assert await person_rows.history_repository(cfg.org, cfg.namespace) == "org/app"
    ch.state["pr_history_source"] = "fork/app"
    assert await person_rows.history_repository(cfg.org, cfg.namespace) == "fork/app"
    assert await person_rows.history_repository(cfg.org, "docs") == ""


def test_the_gate_constant_names_its_file() -> None:
    names = [p.name for p in MIGRATIONS.glob("*_pr_history_source_gate.sql")]
    assert names == [f"{step.PR_HISTORY_SOURCE_MIGRATION:03d}_pr_history_source_gate.sql"]

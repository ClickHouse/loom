"""The one-time step of an entry whose stored history is another repository's
(`server.code.app.pr_history_source`): when it runs, what it waits for, and that its record
is the last write. What it deletes and keeps on a real store is
tests/integration/test_pr_history_source.py."""

from __future__ import annotations

import ast
from collections.abc import Iterator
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
    monkeypatch.setattr(step.run_links, "take_back", AsyncMock())
    monkeypatch.setattr(step.repo_registry, "read_registry", AsyncMock(return_value=True))
    monkeypatch.setattr(step, "repo_for_namespace", lambda _org, _ns: _entry())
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
    assert named.await_args.args[:3] == (cfg.org, cfg.namespace, "github.com/org/app")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("live", "recorded", "left"),
    [
        ([], "fork/app", ""),
        ([step.PR_HISTORY_SOURCE_MIGRATION], "fork/app", "stop every"),
        ([step.PR_HISTORY_SOURCE_MIGRATION - 1], "fork/app", ""),
        ([], "", None),
    ],
)
async def test_a_history_is_handed_back_once_no_process_of_this_build_lives(
    monkeypatch: pytest.MonkeyPatch, live: list[int], recorded: str, left: str | None
) -> None:
    """`left`: why it stays, '' when it goes, None when there is nothing to hand back."""
    held_leases(monkeypatch)
    monkeypatch.setattr(step, "get_client", lambda: None)
    beats = AsyncMock(return_value=[{"schema_version": v} for v in live])
    monkeypatch.setattr(step.instances, "read_live", beats)
    ch = _CH(**({"pr_history_source": recorded} if recorded else {}))
    ready, line = await step.hand_back(_entry(), CodeRepo(ch))
    assert ready is (left != "stop every") and (left or "") in line
    assert ch.writes == ([*DELETED, ("pr_history_source", "org/app")] if left == "" else [])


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

    async def of(repository: str) -> str:
        return repository

    assert await person_rows.of_history(cfg.org, cfg.namespace, of) == "org/app"
    ch.state["pr_history_source"] = "fork/app"
    assert await person_rows.of_history(cfg.org, cfg.namespace, of) == "fork/app"
    assert await person_rows.of_history(cfg.org, "docs", of) == ""


def test_the_gate_constant_names_its_file() -> None:
    names = [p.name for p in MIGRATIONS.glob("*_pr_history_source_gate.sql")]
    assert names == [f"{step.PR_HISTORY_SOURCE_MIGRATION:03d}_pr_history_source_gate.sql"]


SERVER = Path(__file__).resolve().parents[2] / "server"
# What stores something made of the change history: a call that names one of its tables or
# cursors, or one of these.
STORED = {
    "code_pr_history",
    "code_gh_items",
    "code_pr_reviews",
    "code_review_briefs",
    *step._CURSORS,
}
STORES = {
    "record_trailers",
    "enqueue_reads",
    "resolve_pending",
    "strip_text_rows",
    "extract_pr",
    "_set_cursor",
}
# The writers outside `held` and `lease`, each with why the source cannot move under it.
ELSEWHERE = {
    "server/cli/code_prs.py:_backfill_prs_forgejo": "a Forgejo entry's source never changes",
    "server/code/workers/pr_history.py:sync_git": "a mirror's history has no other source",
    "server/code/workers/pr_history.py:_sync_entry": "`resolve_pending` holds it to write",
    "server/code/workers/pr_history.py:_sync_repo": "`_set_cursor` holds it",
    "server/code/workers/pr_history.py:walk_window": "`_set_cursor` holds it",
    "server/code/workers/pr_decisions.py:_read_one": "under the trunk's `mining_lease`",
}


def _writers() -> Iterator[tuple[str, bool]]:
    """(file:function, whether it is inside `held` or `lease`) of each such call."""

    def visit(node: ast.AST, where: str, function: str, held: bool) -> Iterator[tuple[str, bool]]:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        if isinstance(node, ast.AsyncWith):
            held = held or any(
                ast.unparse(i).startswith(("pr_history_source.held(", "pr_history_source.lease("))
                or ast.unparse(i) == "history"
                for i in node.items
            )
        if isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else ""
            name = node.func.id if isinstance(node.func, ast.Name) else name
            named = {a.value for a in node.args if isinstance(a, ast.Constant)}
            of_history = named & STORED or where.endswith("workers/pr_history.py")
            table = name in ("insert_rows", "set_state") and of_history
            verdict = name == "insert_rows" and where.endswith("workers/backport_gaps.py")
            if table or verdict or name in STORES:
                yield f"{where}:{function}", held
        for child in ast.iter_child_nodes(node):
            yield from visit(child, where, function, held)

    for path in sorted(SERVER.rglob("*.py")):
        text = path.read_text()
        if any(word in text for word in (*STORED, *STORES, "code_backport_gaps")):
            yield from visit(ast.parse(text), str(path.relative_to(SERVER.parent)), "", False)


def test_every_writer_of_the_history_holds_its_source() -> None:
    """A new one that does not is listed here with why, or goes inside
    `pr_history_source.held`."""
    found = list(_writers())
    assert {where for where, held in found if not held} == set(ELSEWHERE)
    assert {where for where, held in found if held} == {
        "server/cli/code_prs.py:_backfill_assignees",
        "server/cli/code_prs.py:_backfill_items",
        "server/cli/code_prs.py:_backfill_reviews",
        "server/cli/decisions.py:_run",
        "server/code/app/index/review_brief_build.py:store_brief",
        "server/code/workers/backport_gaps.py:refresh_namespace",
        "server/code/workers/pr_history.py:_fill_pr_heads",
        "server/code/workers/pr_history.py:_set_cursor",
        "server/code/workers/pr_history.py:_store_prs",
        "server/code/workers/pr_history.py:_sync_items",
        "server/code/workers/pr_history.py:_sync_reviews",
        "server/erasure/app/speaker_saga.py:step_code_rows",
    }


@pytest.mark.asyncio
async def test_the_step_waits_for_the_trunks_decision_worker(
    monkeypatch: pytest.MonkeyPatch, fleet: AsyncMock
) -> None:
    from server.code.workers import pr_decisions

    cfg, ch = _entry(), _CH()
    mining = f"{pr_decisions.WORKER}:{cfg.org}:{cfg.namespace}"

    async def take(name: str, **_: Any) -> HeldLease:
        if name == mining:
            raise leases.LeaseBusy(name)
        return HeldLease(name)

    monkeypatch.setattr(leases, "take", take)
    assert "another process holds it" in await step.settle(cfg, CodeRepo(ch))
    assert ch.writes == []


@pytest.mark.asyncio
async def test_a_reader_reads_again_while_the_source_moves() -> None:
    cfg, ch = _entry(), _CH(pr_history_source="org/app")
    names = iter(["team/app", "fork/app"])

    async def moves_twice(read_from: str) -> str:
        if name := next(names, ""):
            ch.state["pr_history_source"] = name
        return read_from

    assert await step.steady(cfg, CodeRepo(ch), moves_twice) == "fork/app"

    async def always_moves(read_from: str) -> str:
        ch.state["pr_history_source"] = read_from + "x"
        return read_from

    with pytest.raises(step.SourceMoved):
        await step.steady(cfg, CodeRepo(ch), always_moves)

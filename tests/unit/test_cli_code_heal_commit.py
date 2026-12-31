"""`loom code reconcile --heal` writes at the commit the index is at, over a real mirror: a
file healed at a branch tip the worker has not walked would leave rows of two commits under
one `git_head`, which crossref reads as settled."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import code_maintenance
from server.code.app.index import dependents, reconcile
from server.code.workers import crossref
from tests.unit.code_fixtures import repo_config
from tests.unit.test_code_coverage_watch import _git


class _Store:
    """The rows' commits and blobs, and the entry's state."""

    def __init__(self, rows: dict[str, tuple[str, str]], state: dict[str, str]) -> None:
        self.rows, self.state = rows, state

    async def file_identities(self, _org: str, _ns: str) -> list[tuple[str, str, str]]:
        return [(path, commit, blob) for path, (commit, blob) in self.rows.items()]

    async def get_state(self, _org: str, _ns: str, key: str) -> str:
        return self.state.get(key, "")

    async def all_state(self, _org: str, _ns: str) -> dict[str, dict[str, str]]:
        return {key: {"value": value} for key, value in self.state.items()}


class _World:
    """Commits Z, A and B of a branch whose tip is B: A changes `a.h` and `c.h`, B changes
    `a.h` again and deletes `b.cpp`. The index is at A, its row of `a.h` still at Z."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.work = tmp_path / "work"
        self.work.mkdir()
        _git(self.work, "init", "-q", "-b", "main")
        self.z = self.commit({"a.h": "zero\n", "b.cpp": "one\n", "c.h": "zero\n"})
        self.a = self.commit({"a.h": "one\n", "c.h": "one\n"})
        self.b = self.commit({"a.h": "two\n", "b.cpp": None})
        rows = {"a.h": self.row(self.z, "a.h"), "b.cpp": self.row(self.a, "b.cpp")}
        rows["c.h"] = self.row(self.a, "c.h")
        self.store = _Store(rows, {"git_head": self.a})
        self.steps: list[tuple[str, bool]] = []

        async def heal(_repo: Any, _cfg: Any, head: str, paths: list[str], **_k: Any) -> Any:
            self.store.rows |= {path: self.row(head, path) for path in paths}
            counts = dict.fromkeys(("chunks_new", "chunks_moved", "symbols_moved", "errors"), 0)
            return SimpleNamespace(files=len(paths), **counts)

        async def step(_repo: Any, _cfg: Any, head: str, _owed: Any, **kw: Any) -> None:
            self.steps.append((head, kw["at_head"]))

        async def nothing(*_a: Any, **_k: Any) -> None:
            return None

        async def owed(*_a: Any) -> tuple[dict[str, Any], str]:
            return {}, ""

        monkeypatch.setattr(reconcile, "heal", heal)
        monkeypatch.setattr(reconcile, "owe_dependents", nothing)
        monkeypatch.setattr(reconcile, "resolve_owed_dependents", step)
        monkeypatch.setattr(dependents, "read_owed_record", owed)

    def commit(self, files: dict[str, str | None]) -> str:
        for name, text in files.items():
            if text is None:
                (self.work / name).unlink()
            else:
                (self.work / name).write_text(text)
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-q", "-m", "c")
        return _git(self.work, "rev-parse", "HEAD")

    def row(self, commit: str, path: str) -> tuple[str, str]:
        return commit, _git(self.work, "rev-parse", f"{commit}:{path}")

    def commits(self) -> dict[str, str]:
        return {path: commit for path, (commit, _blob) in self.store.rows.items()}

    def run(self, *, heal: bool = True, limit: int = 0) -> int:
        cfg = repo_config(
            org="acme", namespace="code-x", git_dir=str(self.work / ".git"), git_branch="main"
        )
        args = argparse.Namespace(heal=heal, limit=limit, max_commits=1000, no_fetch=True, show=20)
        if heal:
            embedder = SimpleNamespace(model_name="m")
            return asyncio.run(code_maintenance._heal_stale(self.store, cfg, args, embedder))
        found = asyncio.run(code_maintenance._stale_at_head(self.store, cfg, args))
        return 0 if found else 2


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(tmp_path, monkeypatch)


def test_a_heal_ahead_of_the_index_does_not_leave_an_index_of_two_commits(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    """The stale file is brought to A, not to B, where it would stand beside a `b.cpp` that
    B no longer has. Nothing says so to crossref: no mark names a heal."""
    assert world.run() == 0
    assert crossref._settled(world.store.state, external=False) == (world.a, "")
    assert world.commits() == {"a.h": world.a, "b.cpp": world.a, "c.h": world.a}
    assert world.steps == [(world.a, False)], "a dependent's row may be past the index's commit"
    said = capsys.readouterr().out
    assert f"@ {world.a[:12]}: 1 of 3 paths stale" in said
    assert f"the branch is at {world.b[:12]}" in said


def test_a_heal_brings_a_file_written_past_the_index_back_to_its_commit(world: _World) -> None:
    """The worker's own reconcile, or a heal of an older build, wrote `a.h` at the tip."""
    world.store.rows["a.h"] = world.row(world.b, "a.h")
    assert world.run() == 0
    assert set(world.commits().values()) == {world.a}


@pytest.mark.parametrize(
    ("marks", "said"),
    [
        ({"backfill_cursor:index": "1"}, "a full index run of this entry has not ended"),
        ({"commit_slice": "{a}..{b}:0"}, "is partly indexed"),
    ],
    ids=["full-run", "commit"],
)
def test_a_heal_waits_for_the_work_that_would_skip_its_files(
    world: _World, capsys: pytest.CaptureFixture[str], marks: dict[str, str], said: str
) -> None:
    world.store.state |= {k: v.format(a=world.a, b=world.b) for k, v in marks.items()}
    before = world.commits()
    assert world.run() == 2
    err = capsys.readouterr().err
    assert "refusing a heal: " in err and said in err
    assert world.commits() == before and world.steps == []
    assert world.run(heal=False) == 0, "the measure writes nothing, so it runs"


@pytest.mark.parametrize(
    "marks",
    [{"backfill_cursor:index-twin": "1"}, {"commit_slice": "{z}..{b}:1"}],
    ids=["twin-run", "commit-of-another-base"],
)
def test_a_heal_runs_beside_work_that_skips_none_of_its_files(
    world: _World, marks: dict[str, str]
) -> None:
    world.store.state |= {k: v.format(z=world.z, b=world.b) for k, v in marks.items()}
    assert world.run() == 0
    assert set(world.commits().values()) == {world.a}


def test_a_heal_under_a_limit_writes_that_many_files_at_the_index_s_commit(world: _World) -> None:
    world.store.rows["c.h"] = world.row(world.z, "c.h")
    assert world.run(limit=1) == 0
    assert world.commits() == {"a.h": world.a, "b.cpp": world.a, "c.h": world.z}


@pytest.mark.parametrize("state", [{}, {"git_head": "{b}"}], ids=["no-head", "caught-up"])
def test_a_heal_runs_at_the_tip_when_no_older_commit_answers_for_the_index(
    world: _World, state: dict[str, str]
) -> None:
    world.store.state = {k: v.format(b=world.b) for k, v in state.items()}
    assert world.run() == 0
    assert world.commits()["a.h"] == world.b and world.steps == [(world.b, True)]


@pytest.mark.parametrize("heal", [True, False], ids=["heal", "measure"])
def test_a_clone_without_the_index_s_commit_measures_nothing(
    world: _World, capsys: pytest.CaptureFixture[str], heal: bool
) -> None:
    """Every diff would fail there, and the run would answer that no path is stale."""
    world.store.state["git_head"] = "9" * 40
    before = json.dumps(world.commits())
    assert world.run(heal=heal) == 2
    assert "a commit the clone does not hold" in capsys.readouterr().err
    assert json.dumps(world.commits()) == before

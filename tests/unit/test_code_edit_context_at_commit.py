"""`at_commit` on code.edit_context: `path:line` and `path:symbol` names read at an older
commit are answered at the indexed head, on a real bare mirror of a made-up repository."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest

from server.code.api.models_symbol import (
    CodeEditContextInput,
    CodeEditContextTarget,
    CodeSymbolOutput,
)
from server.code.app import at_commit
from server.code.app.index import mirrors
from server.code.app.symbol import lines_at
from server.code.app.symbol import symbol as handler
from server.core.errors import ValidationError
from tests.unit.code_fixtures import repo_config


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _lines(n: int, tag: str) -> str:
    return "".join(f"{tag}{i}\n" for i in range(1, n + 1))


@pytest.fixture
def mirror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """A commit, then a head that adds two lines at the top of `app/jobs.cc` and rewrites
    its old line 5, renames `lib/old.cc` to `lib/new.cc` with one line added above line 3,
    deletes `gone.cc` and adds `later.cc`; `steady.cc` is the same at both."""
    empty = tmp_path / "gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    wt = tmp_path / "w"
    (wt / "app").mkdir(parents=True)
    (wt / "lib").mkdir()
    _git(wt, "init", "-q", "-b", "main")
    _git(wt, "config", "user.email", "t@example.invalid")
    _git(wt, "config", "user.name", "t")
    jobs = _lines(10, "j")
    (wt / "app/jobs.cc").write_text(jobs)
    (wt / "lib/old.cc").write_text(_lines(20, "o"))
    (wt / "gone.cc").write_text("g\n")
    (wt / "steady.cc").write_text("s\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "merge of the reviewed PR")
    old = _git(wt, "rev-parse", "HEAD")
    (wt / "app/jobs.cc").write_text("new1\nnew2\n" + jobs.replace("j5\n", "rewritten\n"))
    _git(wt, "mv", "lib/old.cc", "lib/new.cc")
    (wt / "lib/new.cc").write_text(_lines(20, "o").replace("o3\n", "added\no3\n"))
    _git(wt, "rm", "-q", "gone.cc")
    (wt / "later.cc").write_text("l\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "later work")
    head = _git(wt, "rev-parse", "HEAD")
    _git(tmp_path, "clone", "-q", "--bare", str(wt), "mirror.git")
    git_dir = str(tmp_path / "mirror.git")
    cfg = repo_config(git_dir=git_dir, git_remote="https://github.com/o/r.git")

    async def served(c: Any, *, op: str = "", head: str = "") -> tuple[str, str]:
        return git_dir, ""

    monkeypatch.setattr(mirrors, "history_dir", served)
    monkeypatch.setattr(at_commit, "repo_for_namespace", lambda org, ns: cfg)
    return {"git_dir": git_dir, "old": old, "head": head}


def _at(mirror: dict[str, str]) -> at_commit.AtCommit:
    return at_commit.AtCommit(sha=mirror["old"], head=mirror["head"], git_dir=mirror["git_dir"])


def test_each_name_is_read_at_the_head(mirror) -> None:
    names = [
        "app/jobs.cc:3",  # moved by the two lines added above it
        "app/jobs.cc:5",  # rewritten since
        "lib/old.cc:10",  # renamed, and one line added above it
        "lib/old.cc:Thing::run",  # renamed
        "gone.cc:1",  # deleted since
        "steady.cc:1",  # the same at both
        "Thing::run",  # a name without a file
    ]
    at_head, moved = asyncio.run(lines_at.names_at_head(_at(mirror), names, op="code.edit_context"))
    assert at_head == [
        "app/jobs.cc:5",
        "app/jobs.cc:7",
        "lib/new.cc:11",
        "lib/new.cc:Thing::run",
        "gone.cc:1",
        "steady.cc:1",
        "Thing::run",
    ]
    assert moved == [
        {"name": "app/jobs.cc:3", "at_head": "app/jobs.cc:5", "changed_since_at": False},
        {"name": "app/jobs.cc:5", "at_head": "app/jobs.cc:7", "changed_since_at": True},
        {"name": "lib/old.cc:10", "at_head": "lib/new.cc:11", "changed_since_at": False},
        {
            "name": "lib/old.cc:Thing::run",
            "at_head": "lib/new.cc:Thing::run",
            "changed_since_at": False,
        },
        {"name": "gone.cc:1", "at_head": "", "changed_since_at": True},
    ]


def test_at_the_head_the_names_are_unchanged(mirror) -> None:
    at = at_commit.AtCommit(sha=mirror["head"], head=mirror["head"], git_dir="")
    names = ["app/jobs.cc:3"]
    assert asyncio.run(lines_at.names_at_head(at, names, op="code.edit_context")) == (names, [])


def test_a_file_the_commit_does_not_hold_is_refused(mirror) -> None:
    with pytest.raises(ValidationError, match="does not hold later.cc"):
        asyncio.run(lines_at.names_at_head(_at(mirror), ["later.cc:1"], op="code.edit_context"))


class _State:
    def __init__(self, head: str) -> None:
        self.head = head

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.head if key == "git_head" else ""


def test_a_batch_reads_the_heads_names_and_answers_under_the_callers(mirror, monkeypatch) -> None:
    asked: list[list[str]] = []

    async def batched(input: CodeEditContextInput, **_kw: Any) -> CodeSymbolOutput:
        asked.append(list(input.names))
        targets = [CodeEditContextTarget(name=n, status="not_found") for n in input.names]
        return CodeSymbolOutput(definitions=[], edit_targets=targets)

    monkeypatch.setattr(handler, "_batched_edit_context", batched)
    monkeypatch.setattr(handler, "CodeRepo", lambda: _State(mirror["head"]))
    names = ["app/jobs.cc:3", "steady.cc:1"]
    query = CodeEditContextInput(org="o", namespace="n", names=names, at_commit=mirror["old"][:12])
    out = asyncio.run(handler._edit_context_at_commit(query))
    assert asked == [["app/jobs.cc:5", "steady.cc:1"]]
    assert [t.name for t in out.edit_targets] == names
    wire = out.model_dump()
    assert wire["at_commit"] == {
        "sha": mirror["old"],
        "head": mirror["head"],
        "names": [{"name": "app/jobs.cc:3", "at_head": "app/jobs.cc:5", "changed_since_at": False}],
    }
    # without `at_commit` the block is off the wire
    assert "at_commit" not in CodeSymbolOutput(definitions=[]).model_dump()


def test_one_name_is_read_at_the_head(mirror, monkeypatch) -> None:
    asked: list[str] = []

    async def single(input: CodeEditContextInput) -> CodeSymbolOutput:
        asked.append(input.name)
        return CodeSymbolOutput(definitions=[])

    monkeypatch.setattr(handler, "_single_edit_context", single)
    monkeypatch.setattr(handler, "CodeRepo", lambda: _State(mirror["head"]))
    query = CodeEditContextInput(
        org="o", namespace="n", name="lib/old.cc:10", at_commit=mirror["old"]
    )
    out = asyncio.run(handler._edit_context_at_commit(query))
    assert asked == ["lib/new.cc:11"]
    assert out.at_commit["names"] == [
        {"name": "lib/old.cc:10", "at_head": "lib/new.cc:11", "changed_since_at": False}
    ]


def test_a_line_is_placed_by_the_hunks_above_and_around_it() -> None:
    from server.code.domain.lines_since import Hunk, Placed, hunks, placed

    diff = "@@ -2,0 +3,2 @@\n+a\n+b\n@@ -5 +7 @@\n-x\n+y\n@@ -8,2 +9,0 @@\n-p\n-q\n"
    assert hunks(diff) == [Hunk(2, 0, 3, 2), Hunk(5, 1, 7, 1), Hunk(8, 2, 9, 0)]
    blocks = hunks(diff)
    assert placed(blocks, 1) == Placed(1, False)  # above every hunk
    assert placed(blocks, 3) == Placed(5, False)  # below the two lines added
    assert placed(blocks, 5) == Placed(7, True)  # rewritten
    assert placed(blocks, 9) == Placed(10, True)  # removed: the line after the cut
    assert placed(blocks, 12) == Placed(12, False)  # +2 and -2 above it

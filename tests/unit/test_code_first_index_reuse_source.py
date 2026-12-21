"""The first index of a branch takes its vectors from the indexed sibling whose tree differs
from the branch head in the fewest files, and from the entry the branch was added from
whenever that cannot be told (`bootstrap.reuse_source`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import bootstrap, gitrepo
from tests.unit.code_fixtures import repo_config

_TREES = {
    "code-branch": {"a": "1", "b": "2", "c": "3"},
    "code-far": {"a": "1", "b": "x", "c": "y"},
    "code-near": {"a": "1", "b": "2", "c": "z"},
    "code-near2": {"a": "1", "b": "2", "c": "w"},
    "code-from": {"a": "1", "b": "q", "c": "3", "d": "4"},
}


class _World:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.members: list[Any] = []
        self.heads: dict[str, str] = {}
        self.mirror_has = True
        self.git_error = False

        async def trees(cfg: Any, sha: str) -> dict[str, str]:
            return _TREES[cfg.namespace]

        async def has_commit(git_dir: str, sha: str) -> bool:
            if self.git_error:
                raise gitrepo.GitError("boom")
            return self.mirror_has

        monkeypatch.setattr(bootstrap, "_tree_in_scope", trees)
        monkeypatch.setattr(gitrepo, "has_commit", has_commit)
        monkeypatch.setattr(
            "server.code.domain.index.repos.repo_members", lambda org, repo: list(self.members)
        )

    def entry(self, ns: str, **kw: Any) -> Any:
        d = self.tmp_path / ns
        d.mkdir(exist_ok=True)
        kw.setdefault("git_dir", str(d))
        cfg = repo_config(org="o", namespace=ns, repo="Org/Repo", **kw)
        self.members.append(cfg)
        self.heads[ns] = "a" * 40
        return cfg

    def repo(self) -> AsyncMock:
        repo = AsyncMock()

        async def get_state(org: str, ns: str, key: str) -> str:
            return self.heads.get(ns, "") if key == "git_head" else ""

        repo.get_state.side_effect = get_state
        return repo


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(tmp_path, monkeypatch)


async def _source(world: _World, branch: Any) -> str:
    return await bootstrap.reuse_source(branch, world.repo(), "b" * 40)


async def test_the_nearest_sibling_wins_over_the_entry_the_branch_was_added_from(
    world: _World,
) -> None:
    branch = world.entry("code-branch", embed_reuse_from="code-from")
    world.entry("code-from")
    world.entry("code-far")
    world.entry("code-near")
    assert await _source(world, branch) == "code-near"


async def test_a_tie_takes_the_entry_the_branch_was_added_from(world: _World) -> None:
    branch = world.entry("code-branch", embed_reuse_from="code-from")
    world.entry("code-near")
    world.entry("code-near2")
    assert await _source(world, branch) == "code-from"


async def test_no_sibling_takes_the_entry_the_branch_was_added_from(world: _World) -> None:
    branch = world.entry("code-branch", embed_reuse_from="code-from")
    assert await _source(world, branch) == "code-from"


async def test_a_sibling_without_a_first_index_is_no_candidate(world: _World) -> None:
    branch = world.entry("code-branch", embed_reuse_from="code-from")
    world.entry("code-near")
    world.heads["code-near"] = ""
    assert await _source(world, branch) == "code-from"


async def test_a_sibling_whose_mirror_is_not_on_this_worker_is_no_candidate(
    world: _World,
) -> None:
    branch = world.entry("code-branch", embed_reuse_from="code-from")
    world.entry("code-near", git_dir=str(world.tmp_path / "absent"))
    assert await _source(world, branch) == "code-from"


async def test_a_sibling_whose_commit_is_not_in_its_mirror_is_no_candidate(
    world: _World,
) -> None:
    branch = world.entry("code-branch", embed_reuse_from="code-from")
    world.entry("code-near")
    world.mirror_has = False
    assert await _source(world, branch) == "code-from"


async def test_a_restricted_sibling_is_taken_only_by_a_restricted_branch(world: _World) -> None:
    open_branch = world.entry("code-branch", embed_reuse_from="code-from")
    world.entry("code-near", classification="restricted")
    assert await _source(world, open_branch) == "code-from"
    world.members.clear()
    closed = world.entry("code-branch", embed_reuse_from="code-from", classification="restricted")
    world.entry("code-near", classification="restricted")
    assert await _source(world, closed) == "code-near"


async def test_a_git_error_takes_the_entry_the_branch_was_added_from(world: _World) -> None:
    branch = world.entry("code-branch", embed_reuse_from="code-from")
    world.entry("code-near")
    world.git_error = True
    assert await _source(world, branch) == "code-from"

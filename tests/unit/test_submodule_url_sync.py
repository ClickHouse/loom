"""A submodule the repository moved to another remote is fetched from the new one: the
compiler tiers' checkouts outlive a .gitmodules change, and `submodule update` alone
keeps fetching from the URL a submodule was first initialized with."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.code.app.index import compiler_tier
from tests.unit.code_fixtures import repo_config
from tests.unit.git_repo import git as _plain_git


def _git(cwd: Path, *args: str) -> str:
    # file:// submodules are refused by default since git 2.38.1
    return _plain_git(cwd, "-c", "protocol.file.allow=always", *args).strip()


def _repo(path: Path, file: str) -> str:
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    (path / file).write_text(file)
    _git(path, "add", file)
    _git(path, "commit", "-qm", file)
    return _git(path, "rev-parse", "HEAD")


@pytest.mark.asyncio
async def test_a_submodule_moved_to_another_remote_is_fetched_from_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = tmp_path / "old"
    _repo(old, "a")
    # the new remote is a fork: the old history plus a commit only the fork has
    new = tmp_path / "new"
    _git(tmp_path, "clone", "-q", str(old), str(new))
    (new / "b").write_text("b")
    _git(new, "add", "b")
    _git(new, "commit", "-qm", "b")
    fork_only = _git(new, "rev-parse", "HEAD")

    top = tmp_path / "top"
    _repo(top, "readme")
    _git(top, "submodule", "add", "-q", old.as_uri(), "sub")
    _git(top, "commit", "-qm", "sub")
    checkout = tmp_path / "checkout"
    _git(tmp_path, "clone", "-q", str(top), str(checkout))
    _git(checkout, "submodule", "update", "--init", "-q")

    # the repository moves the submodule to the fork and pins the fork's commit
    _git(top, "config", "-f", ".gitmodules", "submodule.sub.url", new.as_uri())
    _git(top / "sub", "fetch", "-q", new.as_uri(), "main")
    _git(top / "sub", "checkout", "-q", fork_only)
    _git(top, "add", ".gitmodules", "sub")
    _git(top, "commit", "-qm", "move sub")
    _git(checkout, "pull", "-q", "--no-recurse-submodules")

    async def git(cwd: Path, *args: str, **_: Any) -> None:
        _git(cwd, *args)

    monkeypatch.setattr(compiler_tier, "git", git)
    await compiler_tier.update_submodules(checkout, repo_config())
    assert _git(checkout / "sub", "rev-parse", "HEAD") == fork_only


@pytest.mark.asyncio
async def test_a_nested_submodule_moved_with_its_parent_is_fetched_in_the_same_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = tmp_path / "old"
    _repo(old, "a")
    new = tmp_path / "new"
    _git(tmp_path, "clone", "-q", str(old), str(new))
    (new / "b").write_text("b")
    _git(new, "add", "b")
    _git(new, "commit", "-qm", "b")
    fork_only = _git(new, "rev-parse", "HEAD")

    # mid has the nested submodule; top pins mid
    mid = tmp_path / "mid"
    _repo(mid, "m")
    _git(mid, "submodule", "add", "-q", old.as_uri(), "leaf")
    _git(mid, "commit", "-qm", "leaf")
    top = tmp_path / "top"
    _repo(top, "readme")
    _git(top, "submodule", "add", "-q", mid.as_uri(), "mid")
    _git(top, "commit", "-qm", "mid")
    checkout = tmp_path / "checkout"
    _git(tmp_path, "clone", "-q", str(top), str(checkout))
    _git(checkout, "submodule", "update", "--init", "--recursive", "-q")

    # mid moves its leaf to the fork, and top pins that mid
    _git(mid, "config", "-f", ".gitmodules", "submodule.leaf.url", new.as_uri())
    _git(mid / "leaf", "fetch", "-q", new.as_uri(), "main")
    _git(mid / "leaf", "checkout", "-q", fork_only)
    _git(mid, "add", ".gitmodules", "leaf")
    _git(mid, "commit", "-qm", "move leaf")
    _git(top / "mid", "pull", "-q", "--no-recurse-submodules")
    _git(top, "add", "mid")
    _git(top, "commit", "-qm", "bump mid")
    _git(checkout, "pull", "-q", "--no-recurse-submodules")

    async def git(cwd: Path, *args: str, **_: Any) -> None:
        _git(cwd, *args)

    monkeypatch.setattr(compiler_tier, "git", git)
    await compiler_tier.update_submodules(checkout, repo_config())
    assert _git(checkout / "mid" / "leaf", "rev-parse", "HEAD") == fork_only

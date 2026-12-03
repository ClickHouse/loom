"""A submodule the repository moved to another remote is fetched from the new one: the
compiler tiers' checkouts outlive a .gitmodules change, and `submodule update` alone
keeps fetching from the URL a submodule was first initialized with."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from server.code.app.index import compiler_tier
from tests.unit.code_fixtures import repo_config

_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "PATH": "/usr/bin:/bin:/usr/local/bin",
}
# file:// submodules are refused by default since git 2.38.1
_FILE_OK = ("-c", "protocol.file.allow=always")


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", *_FILE_OK, *args], cwd=cwd, env=_ENV, capture_output=True, text=True
    )
    if out.returncode:
        raise RuntimeError(out.stderr)
    return out.stdout.strip()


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

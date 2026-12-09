"""A failed `ref_tips` or `merge_base` read raises GitError, which its callers note; git's
own answer for absence (no line for a missing ref, exit 1 for unrelated histories) is an
empty answer."""

from __future__ import annotations

import asyncio
import os

import pytest

from server.code.app.index import gitrepo


def _git_answering(monkeypatch: pytest.MonkeyPatch, answer: str | gitrepo.GitError) -> None:
    async def git(*a, **kw):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(gitrepo, "_git", git)


def test_a_ref_the_mirror_lacks_is_an_empty_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """`for-each-ref` exits 0 with no line for a missing ref."""
    _git_answering(monkeypatch, "")
    assert asyncio.run(gitrepo.ref_tips("/g", "refs/pull/9/head")) == {}


@pytest.mark.parametrize(
    "error",
    [gitrepo.GitError("git rc=128: ", 128), gitrepo.GitTimedOut("git log timed out after 5.0s")],
)
def test_a_failed_ref_read_raises(monkeypatch: pytest.MonkeyPatch, error: gitrepo.GitError) -> None:
    _git_answering(monkeypatch, error)
    with pytest.raises(gitrepo.GitError):
        asyncio.run(gitrepo.ref_tips("/g", "refs/pull/9/head"))


def test_unrelated_history_is_an_empty_merge_base(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exit 1 is git's answer: no common ancestor."""
    _git_answering(monkeypatch, gitrepo.GitError("git rc=1: ", 1))
    assert asyncio.run(gitrepo.merge_base("/g", "a" * 40, "b" * 40)) == ""


@pytest.mark.parametrize(
    "error",
    [
        gitrepo.GitError("git rc=128: ", 128),
        gitrepo.GitError("git rc=-9: ", -9),
        gitrepo.GitTimedOut("git log timed out after 5.0s"),
        # exit 1 that says why: a commit git could not read is no answer of absence
        gitrepo.GitError("git rc=1: error: Could not read", 1, "error: Could not read"),
    ],
)
def test_a_failed_merge_base_read_raises(
    monkeypatch: pytest.MonkeyPatch, error: gitrepo.GitError
) -> None:
    _git_answering(monkeypatch, error)
    with pytest.raises(gitrepo.GitError):
        asyncio.run(gitrepo.merge_base("/g", "a" * 40, "b" * 40))


@pytest.mark.parametrize("value", ["", "--output=/tmp/x"])
def test_a_value_that_is_no_revision_is_no_read(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """No git runs, so nothing failed to read."""
    _git_answering(monkeypatch, gitrepo.GitError("git must not run", 128))
    assert asyncio.run(gitrepo.merge_base("/g", value, "b" * 40)) == ""
    assert asyncio.run(gitrepo.merge_base("/g", "a" * 40, value)) == ""


def test_a_branch_tip_is_empty_for_a_missing_branch_and_raises_on_a_failed_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _git_answering(monkeypatch, "refs/heads/main " + "a" * 40 + "\n")
    assert asyncio.run(gitrepo.branch_tip("/g", "main")) == "a" * 40
    _git_answering(monkeypatch, "")
    assert asyncio.run(gitrepo.branch_tip("/g", "main")) == ""
    _git_answering(monkeypatch, gitrepo.GitError("git rc=128: ", 128))
    with pytest.raises(gitrepo.GitError):
        asyncio.run(gitrepo.branch_tip("/g", "main"))


def _repo(tmp_path) -> tuple[str, dict[str, str]]:
    """A real repository: two commits on `main` (`mid`, `main`, holding `f`) and an
    unrelated root (`other`). (its git dir, the commits by name)"""
    import subprocess

    def git(*args: str) -> str:
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
        env |= {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x"}
        env |= {"GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}
        cmd = ["git", "-C", str(tmp_path), *args]
        return subprocess.run(cmd, check=True, capture_output=True, text=True, env=env).stdout

    tmp_path.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "a")
    shas = {"mid": git("rev-parse", "HEAD").strip()}
    (tmp_path / "f").write_text("x\n")
    git("add", "f")
    git("commit", "-q", "-m", "b")
    shas["main"] = git("rev-parse", "HEAD").strip()
    git("checkout", "-q", "--orphan", "other")
    git("rm", "-q", "-r", "--cached", ".")
    git("commit", "-q", "--allow-empty", "-m", "c")
    shas["other"] = git("rev-parse", "HEAD").strip()
    return str(tmp_path / ".git"), shas


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file whatever its mode")
def test_a_merge_base_git_could_not_read_is_a_failed_read_not_an_absence(tmp_path) -> None:
    """Unrelated histories exit 1 with nothing on stderr; a commit whose object cannot be
    read exits 1 too, and says so."""
    gd, shas = _repo(tmp_path)
    assert asyncio.run(gitrepo.merge_base(gd, shas["main"], shas["other"])) == ""
    mid = shas["mid"]
    obj = tmp_path / ".git" / "objects" / mid[:2] / mid[2:]
    obj.chmod(0)
    try:
        with pytest.raises(gitrepo.GitError):
            asyncio.run(gitrepo.merge_base(gd, shas["main"], mid))
    finally:
        obj.chmod(0o444)


def test_a_capped_read_git_never_answered_raises(tmp_path, monkeypatch) -> None:
    """`cat-file --batch` that dies before its reply is a failed read; a path the commit
    lacks is still None."""
    import shutil

    gd, shas = _repo(tmp_path / "repo")
    read = gitrepo.show_file(gd, shas["main"], "f", max_bytes=1 << 20)
    assert asyncio.run(read) == b"x\n"
    assert asyncio.run(gitrepo.show_file(gd, shas["main"], "nope", max_bytes=1 << 20)) is None
    shim = tmp_path / "bin" / "git"
    shim.parent.mkdir()
    real = shutil.which("git")
    shim.write_text(
        f'#!/bin/sh\nfor a; do [ "$a" = --batch ] && exit 128; done\nexec {real} "$@"\n'
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim.parent}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(gitrepo.GitError):
        asyncio.run(gitrepo.show_file(gd, shas["main"], "f", max_bytes=1 << 20))

"""A failed `ref_tips` or `merge_base` read raises GitError, which its callers note; git's
own answer for absence (no line for a missing ref, exit 1 for unrelated histories) is an
empty answer."""

from __future__ import annotations

import asyncio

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
    "error", [gitrepo.GitError("git rc=128: ", 128), gitrepo.GitError("git timed out")]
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
        gitrepo.GitError("git timed out"),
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


def test_a_commit_git_could_not_read_is_a_failed_read_not_an_absence(tmp_path) -> None:
    """Against a real repository: unrelated histories and a missing commit exit 1 with
    nothing on stderr; a commit whose object cannot be read exits 1 and says so."""
    import os
    import subprocess

    def git(*args: str) -> str:
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
        env |= {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x"}
        env |= {"GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}
        cmd = ["git", "-C", str(tmp_path), *args]
        return subprocess.run(cmd, check=True, capture_output=True, text=True, env=env).stdout

    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "a")
    mid = git("rev-parse", "HEAD").strip()
    git("commit", "-q", "--allow-empty", "-m", "b")
    main = git("rev-parse", "HEAD").strip()
    git("checkout", "-q", "--orphan", "other")
    git("commit", "-q", "--allow-empty", "-m", "c")
    other = git("rev-parse", "HEAD").strip()
    gd = str(tmp_path / ".git")

    assert asyncio.run(gitrepo.merge_base(gd, main, other)) == ""
    assert asyncio.run(gitrepo.holds_commit(gd, "f" * 40)) is False

    obj = tmp_path / ".git" / "objects" / mid[:2] / mid[2:]
    obj.chmod(0)
    try:
        git("checkout", "-q", "main")
        with pytest.raises(gitrepo.GitError):
            asyncio.run(gitrepo.merge_base(gd, main, mid))
        with pytest.raises(gitrepo.GitError):
            asyncio.run(gitrepo.holds_commit(gd, mid))
    finally:
        obj.chmod(0o444)

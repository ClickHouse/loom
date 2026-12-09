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

"""A git read that fails answers as a missing ref or an unrelated history would, and is
listed in `degraded`, so a caller that takes the empty answer as absence still names the
failure; git's own answer for absence is not listed."""

from __future__ import annotations

import asyncio

import pytest

from server.code.app.index import gitrepo
from server.observability import degradations


@pytest.mark.parametrize(
    ("answer", "noted"),
    [
        ("", False),
        (gitrepo.GitError("git rc=128: ", 128), True),
        (gitrepo.GitError("git timed out"), True),
    ],
)
def test_a_ref_the_mirror_lacks_is_an_empty_answer_and_any_git_error_a_failed_read(
    monkeypatch: pytest.MonkeyPatch, answer: str | gitrepo.GitError, noted: bool
) -> None:
    """`for-each-ref` exits 0 with no line for a missing ref."""

    async def git(*a, **kw):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(gitrepo, "_git", git)

    async def read() -> list[str]:
        degradations.begin()
        assert await gitrepo.ref_tips("/g", "refs/pull/9/head") == {}
        return degradations.current()

    assert asyncio.run(read()) == (["git_mirror: refs_unread (GitError)"] if noted else [])


@pytest.mark.parametrize(
    ("error", "noted"),
    [
        (gitrepo.GitError("git rc=1: ", 1), False),
        (gitrepo.GitError("git rc=128: ", 128), True),
        (gitrepo.GitError("git rc=-9: ", -9), True),
        (gitrepo.GitError("git timed out"), True),
    ],
)
def test_only_unrelated_history_is_a_merge_base_answer(
    monkeypatch: pytest.MonkeyPatch, error: gitrepo.GitError, noted: bool
) -> None:
    async def git(*a, **kw):
        raise error

    monkeypatch.setattr(gitrepo, "_git", git)

    async def read() -> list[str]:
        degradations.begin()
        assert await gitrepo.merge_base("/g", "a" * 40, "b" * 40) == ""
        return degradations.current()

    assert asyncio.run(read()) == (["git_mirror: merge_base_unread (GitError)"] if noted else [])

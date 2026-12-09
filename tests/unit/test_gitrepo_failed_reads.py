"""A failed `ref_tips` read raises, as its callers note it; a failed `merge_base` read
answers as unrelated history would and is listed in `degraded`, as its callers do not.
git's own answer for absence is never listed."""

from __future__ import annotations

import asyncio

import pytest

from server.code.app.index import gitrepo
from server.observability import degradations


def _git_answering(monkeypatch: pytest.MonkeyPatch, answer: str | gitrepo.GitError) -> None:
    async def git(*a, **kw):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(gitrepo, "_git", git)


def test_a_ref_the_mirror_lacks_is_an_empty_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """`for-each-ref` exits 0 with no line for a missing ref."""
    _git_answering(monkeypatch, "")

    async def read() -> tuple[dict[str, str], list[str]]:
        degradations.begin()
        return await gitrepo.ref_tips("/g", "refs/pull/9/head"), degradations.current()

    assert asyncio.run(read()) == ({}, [])


@pytest.mark.parametrize(
    "error", [gitrepo.GitError("git rc=128: ", 128), gitrepo.GitError("git timed out")]
)
def test_a_failed_ref_read_raises(monkeypatch: pytest.MonkeyPatch, error: gitrepo.GitError) -> None:
    _git_answering(monkeypatch, error)
    with pytest.raises(gitrepo.GitError):
        asyncio.run(gitrepo.ref_tips("/g", "refs/pull/9/head"))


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
    _git_answering(monkeypatch, error)

    async def read() -> list[str]:
        degradations.begin()
        assert await gitrepo.merge_base("/g", "a" * 40, "b" * 40) == ""
        return degradations.current()

    assert asyncio.run(read()) == (["git_mirror: merge_base_unread (GitError)"] if noted else [])


@pytest.mark.parametrize("value", ["", "--output=/tmp/x"])
def test_a_value_that_is_no_revision_is_no_read(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """No git runs, so nothing failed to read."""
    _git_answering(monkeypatch, gitrepo.GitError("git must not run", 128))

    async def read() -> tuple[str, list[str]]:
        degradations.begin()
        return await gitrepo.merge_base("/g", value, "b" * 40), degradations.current()

    assert asyncio.run(read()) == ("", [])

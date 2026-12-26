"""`gitrepo.path_commits`: per path, the first-parent commits of a range that changed it,
newest first, with their authors, parents and ranks in the range; and `last_commit` for
one path at a commit. A stale link and a document mark name the commit that changed their
code, and a mirrored document's close names the commit that last changed its file.

A defect these fail on: a path matched to an older commit first, a renamed
file found by one of its paths only, a deleted path with no commit, a merge's
second-parent commits counted as the range's (their ranks and authors are not the
trunk's), and a path git quotes in its line output read back as another name."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from server.code.app.index import gitrepo


def _git(cwd: Path, *args: str, author: str = "ada") -> str:
    env = os.environ | {
        "GIT_AUTHOR_NAME": author,
        "GIT_AUTHOR_EMAIL": f"{author}@example.invalid",
        "GIT_COMMITTER_NAME": "ci",
        "GIT_COMMITTER_EMAIL": "ci@example.invalid",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def _commit(wt: Path, files: dict[str, str | None], *, author: str = "ada") -> str:
    for path, text in files.items():
        if text is None:
            _git(wt, "rm", "-q", path)
            continue
        (wt / path).parent.mkdir(parents=True, exist_ok=True)
        (wt / path).write_text(text)
        _git(wt, "add", path)
    _git(wt, "commit", "-q", "-m", "change", author=author)
    return _git(wt, "rev-parse", "HEAD")


@pytest.fixture
def wt(tmp_path: Path) -> Path:
    root = tmp_path / "w"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    return root


def _newest(wt: Path, base: str, head: str, paths: list[str]) -> dict[str, gitrepo.CommitRef]:
    found = asyncio.run(gitrepo.path_commits(str(wt / ".git"), base, head, paths))
    return {path: refs[0] for path, refs in found.items()}


def test_path_commits_newest_first_and_capped(wt: Path) -> None:
    base = _commit(wt, {"a.py": "0\n", "b.py": "0\n"})
    edits = [_commit(wt, {"a.py": f"{n}\n"}) for n in (1, 2, 3)]
    head = _commit(wt, {"b.py": "1\n"})
    git_dir = str(wt / ".git")
    found = asyncio.run(gitrepo.path_commits(git_dir, base, head, ["a.py", "b.py"]))
    assert [(ref.sha, ref.rank, ref.parent) for ref in found["a.py"]] == [
        (edits[2], 1, edits[1]),
        (edits[1], 2, edits[0]),
        (edits[0], 3, base),
    ]
    assert [ref.sha for ref in found["b.py"]] == [head]
    capped = asyncio.run(gitrepo.path_commits(git_dir, base, head, ["a.py"], per_path=2))
    assert [ref.sha for ref in capped["a.py"]] == edits[:0:-1]


def test_each_path_takes_its_newest_commit_with_author_and_rank(wt: Path) -> None:
    base = _commit(wt, {"a.py": "1\n", "b.py": "1\n", "c.py": "1\n"})
    first = _commit(wt, {"a.py": "2\n", "b.py": "2\n"}, author="bob")
    second = _commit(wt, {"a.py": "3\n"}, author="cyd")
    found = _newest(wt, base, second, ["a.py", "b.py", "c.py"])
    assert (found["a.py"].sha, found["a.py"].author, found["a.py"].rank) == (second, "cyd", 0)
    assert (found["b.py"].sha, found["b.py"].author, found["b.py"].rank) == (first, "bob", 1)
    assert "c.py" not in found  # unchanged in the range


def test_a_rename_is_found_by_its_old_and_new_path_and_a_deletion_by_its_path(wt: Path) -> None:
    base = _commit(wt, {"old.py": "x = 1\n", "gone.py": "y = 1\n"})
    _git(wt, "mv", "old.py", "new.py")
    moved = _commit(wt, {})
    deleted = _commit(wt, {"gone.py": None}, author="bob")
    found = _newest(wt, base, deleted, ["old.py", "new.py", "gone.py"])
    assert found["old.py"].sha == found["new.py"].sha == moved
    assert (found["gone.py"].sha, found["gone.py"].author) == (deleted, "bob")


def test_a_merge_counts_on_its_first_parent(wt: Path) -> None:
    base = _commit(wt, {"a.py": "1\n"})
    _git(wt, "checkout", "-q", "-b", "topic")
    _commit(wt, {"a.py": "2\n"}, author="bob")
    _git(wt, "checkout", "-q", "main")
    trunk = _commit(wt, {"other.py": "1\n"})
    _git(wt, "merge", "-q", "--no-ff", "-m", "merge topic", "topic", author="cyd")
    merge = _git(wt, "rev-parse", "HEAD")
    found = _newest(wt, base, merge, ["a.py"])
    assert (found["a.py"].sha, found["a.py"].author, found["a.py"].rank) == (merge, "cyd", 0)
    assert found["a.py"].parent == trunk  # the first of its two


def test_a_commit_is_ranked_as_the_log_of_its_paths_ranks_it(wt: Path) -> None:
    """Also a merge, and with commits of a merged branch after it, which are no steps."""
    base = _commit(wt, {"a.py": "1\n"})
    _git(wt, "checkout", "-q", "-b", "topic")
    _commit(wt, {"a.py": "2\n"}, author="bob")
    _git(wt, "checkout", "-q", "main")
    edited = _commit(wt, {"b.py": "1\n"}, author="ada")
    _git(wt, "merge", "-q", "--no-ff", "-m", "merge topic", "topic", author="cyd")
    head = _commit(wt, {"c.py": "1\n"})
    found = _newest(wt, base, head, ["a.py", "b.py"])
    assert (found["b.py"].sha, found["b.py"].rank) == (edited, 2)
    for ref in found.values():
        assert asyncio.run(gitrepo.ranked_commit(str(wt / ".git"), ref.sha, head)) == ref


def test_a_path_git_would_quote_finds_its_commit(wt: Path) -> None:
    """A quote, a backslash or a tab in a name is C-quoted in git's line output; the
    names are read NUL-separated, as written."""
    odd = ['say "hi".py', "back\\slash.py", "tab\there.py"]
    base = _commit(wt, dict.fromkeys(odd, "1\n"))
    changed = _commit(wt, dict.fromkeys(odd, "2\n"), author="bob")
    found = _newest(wt, base, changed, odd)
    assert {path: (ref.sha, ref.author) for path, ref in found.items()} == dict.fromkeys(
        odd, (changed, "bob")
    )


def test_last_commit_names_the_newest_commit_at_a_commit(wt: Path) -> None:
    first = _commit(wt, {"a.py": "1\n"})
    _commit(wt, {"b.py": "1\n"}, author="bob")
    head = _git(wt, "rev-parse", "HEAD")
    ref = asyncio.run(gitrepo.last_commit(str(wt / ".git"), head, "a.py"))
    assert ref is not None and (ref.sha, ref.author) == (first, "ada")
    assert asyncio.run(gitrepo.last_commit(str(wt / ".git"), head, "none.py")) is None


@pytest.mark.parametrize(
    "when", ["\u00b2", "9" * 12, "9" * 13, pytest.param("9" * 5000, id="5000 digits")]
)
def test_a_block_whose_time_is_no_unix_time_is_no_commit(when: str) -> None:
    """Fails when a commit line's time is read with `str.isdigit` alone, which passes
    digits `int` refuses and sets no length: the block would raise out of the log read
    or be read as a commit, where a block that is no commit line is skipped."""
    sha, parent = "a" * 40, "b" * 40
    log = (
        f"\x00{sha}\x1f{parent}\x1fada\x1f1700000000\x00\nsrc/a\x00"
        f"\x00{'c' * 40}\x1f{sha}\x1fada\x1f{when}\x00\nsrc/b\x00"
    )
    assert list(gitrepo._named_commits(log)) == [
        (gitrepo.CommitRef(sha, "ada", 1700000000, parent=parent), ["src/a"])
    ]


def test_a_line_with_no_time_is_no_commit_whatever_its_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a reader strips the commit line: `str.strip` takes the separator before
    an empty time, and a name of digits then stands where the time does."""
    sha, parent = "a" * 40, "b" * 40
    line = f"{sha}\x1f{parent}\x1f1700000000\x1f"
    assert list(gitrepo._named_commits(f"\x00{line}\x00\nsrc/a\x00")) == []
    assert gitrepo._commit_ref(f"{sha}\x1f{parent}\x1fev\x1f17\x1f") is None

    async def git(_dir: str, *args: str, **_kw: object) -> str:
        return "3\n" if args[0] == "rev-list" else line + "\n"

    monkeypatch.setattr(gitrepo, "_git", git)
    assert asyncio.run(gitrepo.last_commit("/mirror", sha, "src/a")) is None
    assert asyncio.run(gitrepo.ranked_commit("/mirror", sha, parent)) is None


def test_a_commit_that_names_no_path_ends_at_the_next_commit() -> None:
    """Fails when a commit git lists with no name takes the next commit's line as its
    names, or hides it: such a commit's line is followed at once by the next one's."""
    first, second, parent = "a" * 40, "b" * 40, "c" * 40
    log = (
        f"\x00{first}\x1f{second}\x1fada\x1f1700000002\x00"
        f"\x00{second}\x1f{parent}\x1fbob\x1f1700000001\x00\nsrc/a\x00src/b\x00"
    )
    assert list(gitrepo._named_commits(log)) == [
        (gitrepo.CommitRef(first, "ada", 1700000002, parent=second), []),
        (gitrepo.CommitRef(second, "bob", 1700000001, parent=parent), ["src/a", "src/b"]),
    ]


def test_a_name_that_holds_a_commit_line_stays_a_name(wt: Path) -> None:
    """Fails when the log's commits are split on a character a file name can hold: a name
    that holds it and a commit line after it would start a commit of its own, and the
    names after it would be read as changed by a commit the repository does not hold."""
    forged = f"x\x1e{'1' * 40}\x1f{'2' * 40}\x1feve\x1f1600000000"
    odd = ["\x1estart.py", forged, "zz-last.py"]
    base = _commit(wt, dict.fromkeys(odd, "1\n"))
    changed = _commit(wt, dict.fromkeys(odd, "2\n"), author="bob")
    found = _newest(wt, base, changed, odd)
    assert {path: (ref.sha, ref.author) for path, ref in found.items()} == dict.fromkeys(
        odd, (changed, "bob")
    )


def test_an_author_name_that_holds_the_separator_keeps_its_commit(wt: Path) -> None:
    """Fails when the author's name is cut at the field separator: what follows it would
    stand where the time does, and the commit would be dropped as one with no time."""
    sha = _commit(wt, {"a.py": "1\n"}, author="ev\x1fil")
    ref = asyncio.run(gitrepo.last_commit(str(wt / ".git"), sha, "a.py"))
    assert ref is not None and (ref.sha, ref.author) == (sha, "ev\x1fil")


def test_commit_meta_reads_each_line_as_git_wrote_it() -> None:
    """Fails when the log is split with `str.splitlines`, which also breaks on separators a
    subject can hold: a commit whose subject holds one would be left out, and a piece of a
    subject read as a line of its own could put digits `int` refuses where the time
    stands, which raised out of the read. The time is the last field, so a subject that
    holds the field separator keeps its commit."""
    one, two, three = "a" * 40, "b" * 40, "c" * 40
    log = (
        f"{one}\x1fFix x\u2028again\x1f1700000001\n"
        f"{two}\x1fa\u2028x\x1fy\x1f\u00b2\u2028z\x1f1700000002\n"
        f"{three}\x1fplain\x1f{'9' * 12}\n"
    )
    assert gitrepo._commit_meta(log) == {
        one: ("Fix x\u2028again", 1700000001),
        two: ("a\u2028x\x1fy\x1f\u00b2\u2028z", 1700000002),
    }


def test_a_committer_time_no_datetime_holds_is_a_git_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a committer time is any run of digits: a time of twelve digits can be
    past the last year a `datetime` holds, so a caller that turns it into a date raises an
    error that is not git's, which is the one the callers handle. In a chain the head's
    time is the one a caller dates by: an ancestor with none is left out, so one such
    commit does not fail every read of the chain, and a head with none is git's error,
    which names the commit."""
    sha, parent = "a" * 40, "b" * 40
    replies = {"-1": "1700000000\n", "--first-parent": f"{sha} 1700000000\n{parent} 1699999999\n"}

    async def git(_dir: str, *args: str, **_kw: object) -> str:
        return replies[args[1]]

    monkeypatch.setattr(gitrepo, "_git", git)
    assert asyncio.run(gitrepo.commit_time("/mirror", sha)) == 1700000000
    assert asyncio.run(gitrepo.first_parent_times("/mirror", sha, 5)) == [
        (sha, 1700000000),
        (parent, 1699999999),
    ]
    replies["-1"] = "9" * 12 + "\n"
    replies["--first-parent"] = f"{sha} 1700000000\n{parent} {'9' * 12}\n"
    with pytest.raises(gitrepo.GitError, match="Unix time"):
        asyncio.run(gitrepo.commit_time("/mirror", sha))
    assert asyncio.run(gitrepo.first_parent_times("/mirror", sha, 5)) == [(sha, 1700000000)]
    replies["--first-parent"] = f"{sha} {'9' * 12}\n{parent} 1699999999\n"
    with pytest.raises(gitrepo.GitError, match=f"commit {sha[:12]} .*Unix time"):
        asyncio.run(gitrepo.first_parent_times("/mirror", sha, 5))
    replies["--first-parent"] = f"{sha} \n"
    with pytest.raises(gitrepo.GitError, match=f"commit {sha[:12]} .*Unix time"):
        asyncio.run(gitrepo.first_parent_times("/mirror", sha, 5))

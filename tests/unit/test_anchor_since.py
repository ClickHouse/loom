"""Which commit a stale link names when a pass covers several, on real git histories: the
one that changed or removed its code, not the newest of the range, and whether the commit
that removed a definition leaves a doubt about what became of it.

A defect these fail on: a change named at the head or at a later edit of other lines, a
reverted change named as the current one, a change made under a name the file had between
the two ends, deleted code left *possibly renamed* for what a later commit added or for a
constant, a definition its own removing commit may have renamed read as removed, and a
walk that reads versions without a bound."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.code.app import anchor_since, memory_links
from server.code.app.anchor_reads import RepoReads
from server.code.app.anchor_since import Asked, Found, change_commits, removed_plainly, told_commits
from server.code.domain.anchor import cited_fingerprint
from server.code.domain.anchor_rows import FileRead, FollowRow
from tests.unit.git_repo import git
from tests.unit.test_anchor_follow_subject import (
    CNS,
    _anchor,
    _Anchors,
    _files,
    _Repo,
    _Result,
    anchor_follow,
)
from tests.unit.test_anchor_follow_subject import (
    _the_index_and_the_mirror_add_nothing as _the_index_and_the_mirror_add_nothing,
)
from tests.unit.test_anchor_follow_subject import state as state

KEEP = "def keep():\n    return 0\n"
ROWS = "def fetch_rows(n):\n    out = list(range(n))\n    return sorted(out)\n"
EDITED = ROWS.replace("sorted(out)", "sorted(out, reverse=True)")
AGAIN = ROWS.replace("sorted(out)", "sorted(out)[1:]")
UNLIKE = "def warm_up(host, port):\n    connect(host, port).ping()\n"
CONSTANT = '__all__ = ["keep"]\n'
A = "pkg/a.py"

type Version = dict[str, str | None]


def _a(*parts: str) -> Version:
    return {A: "\n\n".join((KEEP, *parts))}


@pytest.fixture
def repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, state: Any) -> _Repo:
    return _Repo(tmp_path, monkeypatch)


async def _passed(row: FollowRow, checked: str, head: str, files: RepoReads | None = None) -> Any:
    """`row` once one pass followed `checked..head`."""
    subject = _Anchors(row)
    result = _Result()
    await anchor_follow.follow(subject, "o", CNS, checked, head, files or _files(), result)
    assert result.errors == []
    (now,) = subject.rows
    return now


async def _named(repo: _Repo, *versions: Version, files: RepoReads | None = None) -> Any:
    """What one pass over all of `versions` leaves of the anchor on `fetch_rows`, read at
    the first: its state, and the version its commit is (None for no commit of them)."""
    commits = [repo.commit(v) for v in versions]
    now = await _passed(await _anchor(commits[0], A, "fetch_rows"), commits[0], commits[-1], files)
    since = now["changed_since"]
    return now["state"], commits.index(since) if since in commits else None


async def test_middle_commit_is_named(repo: _Repo) -> None:
    files = _files()
    named = await _named(repo, _a(ROWS), _a(EDITED), _a(EDITED, UNLIKE), files=files)
    assert named == ("changed", 1)
    assert (files.since_walks, files.since_capped) == (1, 0)


async def test_a_pass_of_one_commit_reads_no_version_for_it(repo: _Repo) -> None:
    files = _files()
    before = files.versions_left
    assert await _named(repo, _a(ROWS), _a(EDITED), files=files) == ("changed", 1)
    assert (files.versions_left, files.since_walks) == (before, 0)


@pytest.mark.parametrize(
    ("versions", "named"),
    [
        # changed, reverted, changed: the change that stands
        ([_a(ROWS), _a(EDITED), _a(ROWS), _a(AGAIN)], ("changed", 3)),
        # changed twice: its code left the known text at the first
        ([_a(ROWS), _a(EDITED), _a(AGAIN)], ("changed", 1)),
        # the file renamed twice, the code edited under the name between
        (
            [
                _a(ROWS),
                {A: None, "pkg/b.py": f"{KEEP}\n\n{ROWS}"},
                {"pkg/b.py": f"{KEEP}\n\n{EDITED}"},
                {"pkg/b.py": None, "pkg/c.py": f"{KEEP}\n\n{EDITED}"},
            ],
            ("changed", 2),
        ),
        # removed beside a constant, with another edit after it
        ([_a(ROWS), {"pkg/z.py": "Z = 1\n"}, _a(CONSTANT), _a(CONSTANT, "X = 1\n")], ("missing", 2)),
        # removed beside a function not like it: it may be what it became
        ([_a(ROWS), {"pkg/z.py": "Z = 1\n"}, _a(UNLIKE), _a(UNLIKE, "X = 1\n")], ("unresolved", 2)),
        # removed plainly: what a later commit adds is not it
        ([_a(ROWS), _a(), _a(UNLIKE)], ("missing", 1)),
        # removed, put back and removed again
        ([_a(ROWS), _a(), _a(ROWS), _a(), _a("X = 1\n")], ("missing", 3)),
        # its file deleted, after an edit of it
        ([_a(ROWS), _a(ROWS, UNLIKE), {A: None, "k.py": "K = 1\n"}, {"k.py": "K = 2\n"}], ("missing", 2)),
        # its commit gave it another name, which a later one rewrote past recognition: the
        # removing commit did not remove it plainly
        (
            [
                _a(ROWS),
                _a(ROWS.replace("fetch_rows", "load_rows")),
                _a("def load_rows(db, table):\n    with db.cursor() as c:\n        c.run(table)\n"),
            ],
            ("unresolved", 1),
        ),
    ],
)  # fmt: skip
async def test_the_commit_of_a_change_over_several_commits(
    repo: _Repo, versions: list[Version], named: tuple[str, int]
) -> None:
    assert await _named(repo, *versions) == named


async def test_a_merged_change_names_its_merge(repo: _Repo) -> None:
    c0 = repo.commit(_a(ROWS))
    git(repo.root, "checkout", "-q", "-b", "topic")
    repo.commit(_a(EDITED))
    git(repo.root, "checkout", "-q", "main")
    repo.commit({"pkg/z.py": "Z = 1\n"})
    git(repo.root, "merge", "-q", "--no-ff", "-m", "m", "topic")
    merge = git(repo.root, "rev-parse", "HEAD").strip()
    head = repo.commit(_a(EDITED, UNLIKE))
    now = await _passed(await _anchor(c0, A, "fetch_rows"), c0, head)
    assert (now["state"], now["changed_since"]) == ("changed", merge)


async def test_an_unresolved_link_whose_code_was_deleted_becomes_missing(repo: _Repo) -> None:
    """A link stored `unresolved` for a definition a later commit added is settled by the
    commit that removed its code; one that commit leaves in doubt stays as it is."""
    c0, c1, c2 = repo.commit(_a(ROWS)), repo.commit(_a()), repo.commit(_a(UNLIKE))
    head = repo.commit(_a(UNLIKE, "X = 1\n"))
    row = await _anchor(c0, A, "fetch_rows")
    stored: Any = {**row, "state": "unresolved", "changed_since": c2}
    now = await _passed(stored, c2, head)
    assert (now["state"], now["changed_since"], now["checked_commit"]) == ("missing", c1, c0)


async def test_code_that_came_back_changed_names_the_commit_it_came_back_at(repo: _Repo) -> None:
    c0, c1 = repo.commit(_a(ROWS)), repo.commit(_a())
    c2, head = repo.commit(_a(EDITED)), repo.commit(_a(EDITED, UNLIKE))
    row: Any = {
        **await _anchor(c0, A, "fetch_rows"),
        "state": "missing",
        "changed_since": c1,
    }
    now = await _passed(row, c1, head)
    assert (now["state"], now["changed_since"]) == ("changed", c2)


class _FileAnchors(_Anchors):
    """File links whose subject cites `fetch_rows`."""

    async def file_reads(
        self, org: str, cns: str, rows: Any, head: str, files: RepoReads
    ) -> list[FileRead | None]:
        read = [await files.at(head, path) if path else None for _, path in rows]
        return [
            FileRead(cited_fingerprint(f.lines, ["fetch_rows"]), replaced=False, defined=[])
            if f
            else None
            for f in read
        ]


@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize(
    ("versions", "named"),
    [
        # the lines it cites edited, then others
        (
            [_a(ROWS), _a(ROWS.replace("(n)", "(n, m)")), _a(ROWS.replace("(n)", "(n, m)"), UNLIKE)],
            ("changed", 1),
        ),
        # edited elsewhere, then deleted
        ([_a(ROWS), _a(ROWS, UNLIKE), {A: None}, {"k.py": "K = 1\n"}], ("missing", 2)),
    ],
)  # fmt: skip
async def test_a_file_link_names_the_commit_of_its_cited_lines_or_its_deletion(
    repo: _Repo, versions: list[Version], named: tuple[str, int], stored: bool
) -> None:
    commits = [repo.commit(v) for v in versions]
    files = _files()
    there = await files.at(commits[0], A)
    assert there is not None
    # one written against no text can only read missing
    cited = cited_fingerprint(there.lines, ["fetch_rows"]) if stored else ""
    row: Any = {
        **await _anchor(commits[0], A, "fetch_rows"),
        **{"qualified_name": "", "anchored_name": "", "body_hash": cited, "checked_hash": cited},
    }
    subject = _FileAnchors(row)
    await anchor_follow.follow(subject, "o", CNS, commits[0], commits[-1], files, _Result())
    (now,) = subject.rows
    since = now["changed_since"]
    expected = named if stored or named[0] == "missing" else ("fresh", None)
    assert (now["state"], commits.index(since) if since else None) == expected


async def test_a_version_that_does_not_parse_names_the_newest_commit(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo
) -> None:
    parsed, broken = memory_links.parsed, "BROKEN = 1\n"

    async def some_parse(org: str, cns: str, commit: str, path: str) -> Any:
        file = await parsed(org, cns, commit, path)
        if file and broken.strip() in file.lines:
            raise memory_links.ParseFailed(path, "too deep")
        return file

    monkeypatch.setattr(memory_links, "parsed", some_parse)
    versions = [_a(ROWS), _a(EDITED), _a(EDITED, broken), _a(EDITED, UNLIKE)]
    assert await _named(repo, *versions) == ("changed", 3)


@pytest.mark.parametrize(("versions", "left"), [(2, 256), (32, 2)])
async def test_the_versions_a_walk_reads_are_bounded(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo, versions: int, left: int
) -> None:
    monkeypatch.setattr(anchor_since, "_MAX_VERSIONS", versions)
    files = _files()
    files.versions_left = left
    edits = [_a(EDITED), _a(EDITED, UNLIKE), _a(EDITED, "X = 1\n")]
    assert await _named(repo, _a(ROWS), *edits, files=files) == ("changed", 3)
    assert (files.since_walks, files.since_capped, files.versions_left) == (0, 1, left)


async def test_a_base_outside_the_history_names_the_head(repo: _Repo) -> None:
    c0 = repo.commit(_a(ROWS))
    git(repo.root, "checkout", "-q", "--orphan", "rewritten")
    head = repo.commit(_a(EDITED))

    async def never(commit: str) -> bool:
        raise AssertionError("read")

    asked = [Asked((A,), base, never) for base in ("", c0)]
    assert await change_commits(_files(), asked, head) == [Found(head, "")] * 2


async def test_a_second_pass_reads_no_git_for_a_removal(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo
) -> None:
    c0, c1 = repo.commit(_a(ROWS)), repo.commit(_a(UNLIKE))
    c2 = repo.commit(_a())
    unlike, plain = Found(c1, c0, A), Found(c2, c1, A)
    assert not await removed_plainly(_files(), "fetch_rows", unlike)
    assert await removed_plainly(_files(), "warm_up", plain)

    async def read(*_: Any) -> Any:
        raise AssertionError("read again")

    monkeypatch.setattr(RepoReads, "range", read)
    monkeypatch.setattr(RepoReads, "at", read)
    assert not await removed_plainly(_files(), "fetch_rows", unlike)
    assert await removed_plainly(_files(), "warm_up", plain)


async def test_a_move_is_told_of_the_commit_that_made_its_state(repo: _Repo) -> None:
    """The commit its link names with its author and rank; for a move, which names none,
    the newest that changed its file."""
    c0, c1 = repo.commit(_a(ROWS)), repo.commit(_a(EDITED))
    c2 = repo.commit(_a(EDITED, UNLIKE))
    moved_at = repo.commit({A: None, "pkg/b.py": f"{KEEP}\n\n{EDITED}\n\n{UNLIKE}"})
    row, files = await _anchor(c0, A, "fetch_rows"), _files()
    subject = _Anchors(row)
    await anchor_follow.follow(subject, "o", CNS, c0, c2, files, _Result())
    (changed,) = await told_commits(files, subject.written, c2)
    author = git(repo.root, "log", "-1", "--format=%an", c1).strip()
    assert changed is not None and (changed.sha, changed.author, changed.rank) == (c1, author, 1)
    subject = _Anchors(await _anchor(c2, A, "fetch_rows"))
    await anchor_follow.follow(subject, "o", CNS, c2, moved_at, files, _Result())
    assert [m.link.state for m in subject.written if m.link] == ["moved"]
    (moved,) = await told_commits(files, subject.written, moved_at)
    assert moved is not None and moved.sha == moved_at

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
from server.code.app.index.gitrepo import GitTimedOut
from server.code.domain.anchor import cited_fingerprint
from server.code.domain.anchor_rows import FileRead, FollowRow
from tests.unit.git_repo import git
from tests.unit.test_anchor_follow_subject import (
    CNS,
    _anchor,
    _Anchors,
    _defined,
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
BROKEN = "BROKEN = 1\n"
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


@pytest.mark.parametrize("edited_before", [False, True])
async def test_code_that_came_back_changed_names_the_commit_it_came_back_at(
    repo: _Repo, edited_before: bool
) -> None:
    """Also when it came back with the edited text it was last read with."""
    c0 = checked = repo.commit(_a(ROWS))
    row = await _anchor(c0, A, "fetch_rows")
    if edited_before:
        checked = repo.commit(_a(EDITED))
        row["checked_hash"] = (await _anchor(checked, A, "fetch_rows"))["body_hash"]
    gone, back = repo.commit(_a()), repo.commit(_a(EDITED))
    head = repo.commit(_a(EDITED, UNLIKE))
    lost: Any = {**row, "state": "missing", "changed_since": gone, "checked_commit": checked}
    now = await _passed(lost, gone, head)
    assert (now["state"], now["changed_since"]) == ("changed", back)


async def test_a_carried_method_names_the_commit_that_renamed_its_class(repo: _Repo) -> None:
    """Its own text is the same before and after: what it left is its old name."""
    reader = (
        'class Reader:\n    """Reads rows."""\n\n    def get(self, n):\n'
        "        out = list(range(n))\n        return sorted(out)\n\n"
        "    def close(self):\n        self.conn.close()\n\n"
        "    def size(self):\n        return len(self.rows)\n"
    )
    loader = reader.replace("Reader", "Loader").replace("Reads rows", "Loads every row")
    commits = [repo.commit(_a(*v)) for v in [(reader,), (reader, "X = 1\n"), (loader,)]]
    head = repo.commit(_a(loader, UNLIKE))
    row, files = await _anchor(commits[0], A, "get"), _files()
    subject = _Anchors(row)
    await anchor_follow.follow(subject, "o", CNS, commits[0], head, files, _Result())
    (move,) = subject.written
    assert move.link is not None and move.link.carried
    assert (move.link.state, move.link.changed_since) == ("changed", commits[2])
    (told,) = await told_commits(files, [move], head)
    assert told is not None and told.latest.sha == commits[2]


@pytest.mark.parametrize("beside", [(), (UNLIKE,)])
async def test_a_removal_put_back_and_made_again_in_a_later_pass_names_the_later_one(
    repo: _Repo, beside: tuple[str, ...]
) -> None:
    """The first pass keeps where the name left the file: a later pass reads it again once
    the name was there since."""
    c0, c1 = repo.commit(_a(ROWS)), repo.commit(_a(UNLIKE))
    first = await _passed(await _anchor(c0, A, "fetch_rows"), c0, c1)
    assert (first["state"], first["changed_since"]) == ("unresolved", c1)
    repo.commit(_a(ROWS, *beside))
    c3 = repo.commit(_a(*beside))
    now = await _passed(first, c1, c3)
    assert (now["state"], now["changed_since"]) == ("missing", c3)


class _FileAnchors(_Anchors):
    """File links whose subject cites `fetch_rows`, told apart by their version."""

    def key_of(self, row: FollowRow) -> tuple[str, ...]:
        return row["path"], str(row["version"])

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
    parsed = memory_links.parsed

    async def some_parse(org: str, cns: str, commit: str, path: str) -> Any:
        file = await parsed(org, cns, commit, path)
        if file and BROKEN.strip() in file.lines:
            raise memory_links.ParseFailed(path, "too deep")
        return file

    monkeypatch.setattr(memory_links, "parsed", some_parse)
    versions = [_a(ROWS), _a(EDITED), _a(EDITED, BROKEN), _a(EDITED, UNLIKE)]
    assert await _named(repo, *versions) == ("changed", 3)


def _broken_names(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make the read of the names of a version that holds `BROKEN` fail; the commits it
    failed at."""
    names_at = memory_links.names_at
    failed: list[str] = []

    async def some_parse(org: str, cns: str, commit: str, path: str) -> Any:
        file = await memory_links.parsed(org, cns, commit, path)
        if file and BROKEN.strip() in file.lines:
            failed.append(commit)
            raise memory_links.ParseFailed(path, "too deep")
        return await names_at(org, cns, commit, path)

    monkeypatch.setattr(memory_links, "names_at", some_parse)
    return failed


@pytest.mark.parametrize("why", ["bound", "unparsed"])
async def test_a_removal_that_cannot_be_told_names_the_newest_commit_on_the_file(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo, why: str
) -> None:
    if why == "bound":
        monkeypatch.setattr(anchor_follow, "_MAX_EDITS", 0)
    else:
        _broken_names(monkeypatch)
    versions = [_a(ROWS), _a(BROKEN), _a(), {"pkg/z.py": "Z = 1\n"}]
    assert await _named(repo, *versions) == ("missing", 2)


@pytest.mark.parametrize("last", [_a(), _a("# fetch_rows\n")], ids=["read", "unread"])
async def test_a_removal_stands_when_a_later_version_does_not_parse(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo, last: Version
) -> None:
    """Also beside an older namesake, which is no new place of it. The version that failed
    may have put the name back, so each pass reads it again."""
    c0, c1 = repo.commit({**_a(ROWS), "pkg/b.py": ROWS}), repo.commit(_a())
    broken, head = repo.commit(_a("# fetch_rows\n", BROKEN)), repo.commit(last)
    row, namesake = await _anchor(c0, A, "fetch_rows"), await _defined(c0, "pkg/b.py", "fetch_rows")

    async def candidates(*_: Any, **__: Any) -> Any:
        return [namesake]

    monkeypatch.setattr(memory_links, "candidates", candidates)
    failed = _broken_names(monkeypatch)
    for _ in range(2):
        failed.clear()
        now = await _passed(row, c0, head)
        assert (now["state"], now["changed_since"]) == ("missing", c1)
        assert broken in failed


async def test_a_history_git_does_not_read_in_time_names_the_head(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo
) -> None:
    """The recheck keeps its answer: only the commit is not found."""

    async def timed_out(self: RepoReads, ancestor: str, descendant: str) -> bool:
        raise GitTimedOut("git merge-base --is-ancestor timed out")

    monkeypatch.setattr(RepoReads, "is_ancestor", timed_out)
    assert await _named(repo, _a(ROWS), _a(EDITED), _a(EDITED, UNLIKE)) == ("changed", 2)


@pytest.mark.parametrize(("of_file", "walked"), [(False, 2), (True, 1)])
async def test_a_version_two_links_share_is_charged_once(
    repo: _Repo, of_file: bool, walked: int
) -> None:
    """Three versions of one file serve both links' walks. A file link's read asks the
    store too, so each of its versions is charged."""
    both = ROWS.replace("(n)", "(n, m)"), KEEP.replace("return 0", "return 1")
    versions = [(KEEP, ROWS), both, (*both, "X = 1\n"), (*both, "Y = 1\n")]
    commits = [repo.commit({A: "\n\n".join(v)}) for v in versions]
    files = _files()
    files.versions_left = 3
    rows: list[Any] = [await _anchor(commits[0], A, name) for name in ("fetch_rows", "keep")]
    if of_file:
        there = await files.at(commits[0], A)
        assert there is not None
        cited = cited_fingerprint(there.lines, ["fetch_rows"])
        rows = [
            {
                **r,
                **{"version": n, "qualified_name": "", "anchored_name": ""},
                **{"body_hash": cited, "checked_hash": cited},
            }
            for n, r in enumerate(rows)
        ]
    subject = (_FileAnchors if of_file else _Anchors)(*rows)
    await anchor_follow.follow(subject, "o", CNS, commits[0], commits[-1], files, _Result())
    named = [r["changed_since"] for r in subject.rows]
    assert named == [commits[1], commits[1] if walked == 2 else commits[-1]]
    assert (files.since_walks, files.since_capped, files.versions_left) == (walked, 2 - walked, 0)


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

    async def never(commit: str) -> Any:
        raise AssertionError("read")

    asked = [Asked((A,), base, frozenset(), None, False, never) for base in ("", c0)]
    assert await change_commits(_files(), asked, head) == [Found("", "")] * 2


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
    assert changed is not None and changed.first == changed.latest
    assert (changed.latest.sha, changed.latest.author, changed.latest.rank) == (c1, author, 1)
    subject = _Anchors(await _anchor(c2, A, "fetch_rows"))
    await anchor_follow.follow(subject, "o", CNS, c2, moved_at, files, _Result())
    assert [m.link.state for m in subject.written if m.link] == ["moved"]
    (moved,) = await told_commits(files, subject.written, moved_at)
    assert moved is not None and moved.first.sha == moved.latest.sha == moved_at


async def test_a_move_of_code_never_checked_reads_no_history(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo
) -> None:
    """A document that cites a file of a repository not indexed yet has no checked commit."""
    head = repo.commit(_a(ROWS))
    row: Any = {**await _anchor(head, A, "fetch_rows"), "state": "unresolved", "checked_commit": ""}
    files, subject = _files(), _Anchors(row)
    await anchor_follow.follow(subject, "o", CNS, "", head, files, _Result())
    (move,) = subject.written
    assert move.link is not None and move.link.state == "fresh"

    async def read(*_: Any) -> Any:
        raise AssertionError("the whole history")

    monkeypatch.setattr(RepoReads, "path_commits", read)
    assert await told_commits(files, [move], head) == [None]


async def test_another_edit_of_changed_code_keeps_the_first_commit_and_tells_the_later(
    repo: _Repo,
) -> None:
    """A subject whose reader has answered the first change marks the row again with it."""
    c0, c1 = repo.commit(_a(ROWS)), repo.commit(_a(EDITED))
    row = await _passed(await _anchor(c0, A, "fetch_rows"), c0, c1)
    c2, c3 = repo.commit(_a(AGAIN)), repo.commit(_a(AGAIN, UNLIKE))
    subject = _Anchors(row)
    await anchor_follow.follow(subject, "o", CNS, c1, c3, _files(), _Result())
    (move,) = subject.written
    assert move.link is not None and move.link.state == "changed"
    assert (move.link.changed_since, move.edited_at) == (c1, c2)
    (row,) = subject.rows
    subject = _Anchors(row)
    c4 = repo.commit({A: "\n\n".join(("X = 1\n", KEEP, AGAIN, UNLIKE))})  # its lines shift
    await anchor_follow.follow(subject, "o", CNS, c3, c4, _files(), _Result())
    (move,) = subject.written
    assert move.link is not None and (move.link.changed_since, move.edited_at) == (c1, "")

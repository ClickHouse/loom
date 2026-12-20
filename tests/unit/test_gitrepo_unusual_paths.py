"""The git readers the ingest walks by (ls_tree, ls_tree_blobs, diff_files,
diff_name_only) name a file the way show_file reads it. Git C-quotes a path
with non-ASCII bytes or a control character unless told otherwise, and a
quoted name reads back as a missing file: the file would never be indexed
and its deletion would retire nothing."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest

from server.code.app.index import gitrepo
from server.code.app.index.gitrepo import DiffEntry

PLAIN = "src/plain.py"
UNUSUAL = {
    "non_ascii": "src/café.py",
    "cjk": "docs/説明.md",
    "space": "src/with space.py",
    "tab": "src/tab\tname.py",
    "quote": 'src/say "hi".py',
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture(autouse=True)
def _no_user_git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A developer's core.quotePath=false must not be what makes these pass.
    empty = tmp_path / "gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str, str]:
    wt = tmp_path / "w"
    wt.mkdir()
    _git(wt, "init", "-q", "-b", "main")
    _git(wt, "config", "user.email", "t@example.invalid")
    _git(wt, "config", "user.name", "t")
    (wt / "src").mkdir()
    (wt / "docs").mkdir()
    (wt / PLAIN).write_text("a = 1\n")
    (wt / "src/old é.py").write_text("gone = True\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "base")
    base = _git(wt, "rev-parse", "HEAD")
    for path in UNUSUAL.values():
        (wt / path).write_text("b = 2\n")
    _git(wt, "mv", "src/old é.py", "src/new é.py")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "unusual names and a rename")
    return wt / ".git", base, _git(wt, "rev-parse", "HEAD")


@pytest.mark.parametrize("path", [PLAIN, *UNUSUAL.values()])
def test_every_listed_path_is_one_show_file_reads(repo: tuple[Path, str, str], path: str) -> None:
    git_dir, _base, head = str(repo[0]), repo[1], repo[2]
    assert asyncio.run(gitrepo.show_file(git_dir, head, path)) is not None
    assert path in asyncio.run(gitrepo.ls_tree(git_dir, head))
    blobs = asyncio.run(gitrepo.ls_tree_blobs(git_dir, head))
    assert blobs[path] == _git(repo[0].parent, "rev-parse", f"{head}:{path}")


def test_ls_tree_lists_exactly_the_tree(repo: tuple[Path, str, str]) -> None:
    git_dir, _base, head = str(repo[0]), repo[1], repo[2]
    expected = sorted([PLAIN, "src/new é.py", *UNUSUAL.values()])
    assert sorted(asyncio.run(gitrepo.ls_tree(git_dir, head))) == expected
    assert sorted(asyncio.run(gitrepo.ls_tree_blobs(git_dir, head))) == expected
    assert asyncio.run(gitrepo.ls_tree(git_dir, head, ("docs/",))) == [UNUSUAL["cjk"]]


def test_a_gitlink_is_not_one_of_the_listed_paths(tmp_path: Path) -> None:
    """A submodule's entry names a path and holds no file: `ls-tree -r` lists it under the
    entry's type, and a listing that keeps it hands the ingest, the backfill's retirement
    and the gone check a path no blob read can open. Both listings answer blobs only."""
    wt = tmp_path / "w"
    wt.mkdir()
    _git(wt, "init", "-q", "-b", "main")
    _git(wt, "config", "user.email", "t@example.invalid")
    _git(wt, "config", "user.name", "t")
    (wt / "a.py").write_text("a = 1\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "a file")
    first = _git(wt, "rev-parse", "HEAD")
    (wt / "a.py").unlink()
    _git(wt, "update-index", "--add", "--cacheinfo", f"160000,{first},a.py")
    _git(wt, "commit", "-q", "-m", "the file is a gitlink")
    head = _git(wt, "rev-parse", "HEAD")
    assert "160000 commit" in _git(wt, "ls-tree", "-r", head)
    git_dir = str(wt / ".git")
    assert asyncio.run(gitrepo.ls_tree(git_dir, head)) == []
    assert asyncio.run(gitrepo.ls_tree_blobs(git_dir, head)) == {}


def test_the_diff_readers_name_the_real_paths_and_split_a_rename(
    repo: tuple[Path, str, str],
) -> None:
    git_dir, base, head = str(repo[0]), repo[1], repo[2]
    entries = asyncio.run(gitrepo.diff_files(git_dir, base, head))
    assert sorted(entries, key=lambda e: e.path) == sorted(
        [
            DiffEntry(status="D", path="src/old é.py"),
            DiffEntry(status="A", path="src/new é.py"),
            *(DiffEntry(status="A", path=p) for p in UNUSUAL.values()),
        ],
        key=lambda e: e.path,
    )
    assert sorted(asyncio.run(gitrepo.diff_name_only(git_dir, base, head))) == sorted(
        e.path for e in entries
    )
    assert len(asyncio.run(gitrepo.diff_name_only(git_dir, base, head, limit=2))) == 2


def test_name_status_records_with_two_paths_are_split() -> None:
    # --no-renames keeps R and C records out of the ingest's diff, and the parser
    # still reads them field by field: old path then new path
    out = "M\0src/a.py\0R087\0src/old\tx.py\0src/new\tx.py\0C100\0src/b.py\0src/c.py\0D\0z.py\0"
    assert gitrepo.parse_name_status_z(out) == [
        DiffEntry(status="M", path="src/a.py"),
        DiffEntry(status="D", path="src/old\tx.py"),
        DiffEntry(status="A", path="src/new\tx.py"),
        DiffEntry(status="A", path="src/c.py"),
        DiffEntry(status="D", path="z.py"),
    ]
    assert gitrepo.parse_name_status_z("") == []


@pytest.mark.parametrize(
    ("call", "rev_args"),
    [
        (lambda: gitrepo.ls_tree("/g", "a" * 40), 1),
        (lambda: gitrepo.ls_tree_blobs("/g", "a" * 40), 1),
        (lambda: gitrepo.ls_tree_modes("/g", "a" * 40), 1),
        (lambda: gitrepo.diff_files("/g", "a" * 40, "b" * 40), 2),
        (lambda: gitrepo.diff_name_only("/g", "a" * 40, "b" * 40), 2),
    ],
)
def test_the_listings_ask_for_verbatim_nul_records_and_end_options_before_revs(
    monkeypatch: pytest.MonkeyPatch, call: Any, rev_args: int
) -> None:
    argv: list[tuple[str, ...]] = []

    class _Done:
        returncode = 0

        async def communicate(self, *_a: Any) -> tuple[bytes, bytes]:
            return b"", b""

    async def spawn(*args: str, **_kw: Any) -> _Done:
        argv.append(args)
        return _Done()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    asyncio.run(call())
    (args,) = argv
    assert args[:3] == ("git", "-c", "core.quotePath=false")
    assert "-z" in args
    end = args.index("--end-of-options")
    assert args[end + 1 :] == args[-rev_args:]


def test_diff_moved_lists_the_added_the_deleted_and_the_relinked_paths(tmp_path: Path) -> None:
    """A rename is a deletion and an addition, and a link retargeted in place, a file
    turned into a link and a link turned into a file are changes git lists as `M` or `T`,
    each of which can move what a path through it resolves to: `diff_moved` lists the
    first, a name with a tab included, apart from the second, and leaves out an edit of a
    file that is a link at neither end."""
    wt = tmp_path / "m"
    wt.mkdir()
    _git(wt, "init", "-q", "-b", "main")
    for name in ("a.ts", "edit.ts", "f2l.ts", "gone.ts", "old.ts"):
        (wt / name).write_text(f"// {name}\n")
    (wt / "l2f").symlink_to("a.ts")
    (wt / "lnk").symlink_to("a.ts")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    base = _git(wt, "rev-parse", "HEAD")
    (wt / "edit.ts").write_text("// edited\n")
    (wt / "f2l.ts").unlink()
    (wt / "f2l.ts").symlink_to("a.ts")
    (wt / "l2f").unlink()
    (wt / "l2f").write_text("// a file now\n")
    (wt / "lnk").unlink()
    (wt / "lnk").symlink_to("edit.ts")
    (wt / "gone.ts").unlink()
    (wt / "old.ts").rename(wt / "new\tx.ts")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "head")
    head = _git(wt, "rev-parse", "HEAD")
    moved, relinked = asyncio.run(gitrepo.diff_moved(str(wt / ".git"), base, head))
    assert sorted(moved) == sorted(["gone.ts", "new\tx.ts", "old.ts"])
    assert sorted(relinked) == ["f2l.ts", "l2f", "lnk"]
    assert asyncio.run(gitrepo.diff_moved(str(wt / ".git"), head, head)) == ([], [])


def test_blob_ids_of_reads_only_the_pairs_asked_and_in_parts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each revision is read for its own paths alone, `_BLOB_NAMES` names per `cat-file`,
    and a path that holds no blob at a revision is left out of its map."""
    wt = tmp_path / "b"
    wt.mkdir()
    _git(wt, "init", "-q", "-b", "main")
    (wt / "a.txt").write_text("a\n")
    (wt / "b.txt").write_text("b\n")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "one")
    one = _git(wt, "rev-parse", "HEAD")
    (wt / "b.txt").write_text("b2\n")
    (wt / "c.txt").write_text("c\n")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "two")
    two = _git(wt, "rev-parse", "HEAD")
    payloads: list[bytes] = []
    real = gitrepo._git

    async def counted(git_dir: str, *args: str, **kw: Any) -> str:
        if args[:1] == ("cat-file",):
            payloads.append(kw["stdin"])
        return await real(git_dir, *args, **kw)

    monkeypatch.setattr(gitrepo, "_git", counted)
    monkeypatch.setattr(gitrepo, "_BLOB_NAMES", 2)
    wanted = {one: {"a.txt"}, two: {"b.txt", "c.txt", "gone.txt"}}
    found = asyncio.run(gitrepo.blob_ids_of(str(wt / ".git"), wanted))
    assert found == {
        one: {"a.txt": _git(wt, "rev-parse", f"{one}:a.txt")},
        two: {p: _git(wt, "rev-parse", f"{two}:{p}") for p in ("b.txt", "c.txt")},
    }
    names = [line for p in payloads for line in p.decode().splitlines()]
    assert len(payloads) == 2 and sorted(names) == sorted(
        [f"{one}:a.txt", *(f"{two}:{p}" for p in ("b.txt", "c.txt", "gone.txt"))]
    )


def test_blob_ids_of_reads_a_link_through_to_the_blob_it_leads_to(tmp_path: Path) -> None:
    """With `follow`, a link reads as the blob it leads to in the tree, through a link on
    the way, and one that leads out of the tree, whose target here holds a non-ASCII name
    or ends in a newline, or to nothing reads as '', which no blob id is; a path the tree
    lacks is left out, and the answers after an outside target's stay in step, its size
    counted in bytes. Without `follow`, a link reads as its own blob."""
    wt = tmp_path / "f"
    (wt / "a").mkdir(parents=True)
    _git(wt, "init", "-q", "-b", "main")
    (wt / "a" / "module.txt").write_text("module a\n")
    (wt / "a" / "go.mod").symlink_to("module.txt")
    (wt / "conf").symlink_to("a")
    (wt / "via.mod").symlink_to("conf/go.mod")
    (wt / "out.mod").symlink_to("/outside\n")
    (wt / "home.mod").symlink_to("/home/jürgen/設定/go.mod")
    (wt / "gone.mod").symlink_to("missing")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "links")
    head = _git(wt, "rev-parse", "HEAD")
    names = {"a/go.mod", "via.mod", "out.mod", "home.mod", "gone.mod", "nope.mod", "z.mod"}
    (wt / "z.mod").symlink_to("a/module.txt")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "after")
    head = _git(wt, "rev-parse", "HEAD")
    git_dir = str(wt / ".git")
    followed = asyncio.run(gitrepo.blob_ids_of(git_dir, {head: names}, follow=True))
    target = _git(wt, "rev-parse", f"{head}:a/module.txt")
    unread = dict.fromkeys(("out.mod", "home.mod", "gone.mod"), "")
    assert followed == {head: {"a/go.mod": target, "via.mod": target, "z.mod": target, **unread}}
    own = asyncio.run(gitrepo.blob_ids_of(git_dir, {head: {"a/go.mod"}}))
    assert own == {head: {"a/go.mod": _git(wt, "rev-parse", f"{head}:a/go.mod")}}

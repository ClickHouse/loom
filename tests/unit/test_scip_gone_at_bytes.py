"""A mark lives under the key the store spells its path with, and a name that is not
UTF-8 is spelled with `replace` (`src/caf\ufffd.cc`). `git cat-file` answers by bytes, so
that spelling matches nothing and a gone check that trusts it alone retires the mark of a
file the tree still holds.

The gone check (`_gone_at`) reads the tree's names decoded the same way before it calls a
marked path gone — and only the tree's blobs: a path that holds a gitlink is no more a
source file than a path that holds nothing, and its mark retires the way a deletion's
does, where keeping it would leave the rows stale with no document able to clear them.

A name that is not UTF-8 cannot be created on macOS (`open` fails with EIO — APFS refuses
the bytes), so that entry is built in the index with `git update-index --cacheinfo` and
never touches the filesystem. Real git; clickhouse-local holds the state rows.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.code.app.index.scip_delta import ScipDelta, ScipEdge, ScipFile, ScipSymbol, apply_delta
from server.code.domain.index import repos
from server.code.store.index import CodeRepo
from tests.unit import clickhouse_local

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

ORG, NS = "o", "n"
RAW = b"src/caf\xe9.cc"  # c3 a9 replaced by the single byte e9: not UTF-8
KEY = "src/caf\ufffd.cc"  # what `replace` decoding makes of RAW, and the key the store holds
OTHER = "src/other.cc"
LATE = "src/late.cc"
NEWLINE = "src/we\nird.cc"
LINKED = "src/gone.cc"  # a path a commit holds as a gitlink (mode 160000)
DDL = (
    "SET enable_quantized_codec = 1",
    clickhouse_local.ddl("code_chunks"),
    clickhouse_local.ddl("code_index_state"),
    clickhouse_local.ddl("code_symbols"),
    clickhouse_local.ddl("code_edges"),
)


def _git(work: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(work), *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def _git_raw(work: Path, *args: bytes) -> None:
    """A git command whose arguments carry a path as bytes: a name that is not UTF-8
    never passes through a `str`, and never through the filesystem."""
    done = subprocess.run(["git", "-C", str(work).encode(), *args], capture_output=True)
    assert done.returncode == 0, done.stderr


def _tree(work: Path, rev: str) -> bytes:
    """The commit's listing as git writes it: `-z` leaves every name verbatim."""
    done = subprocess.run(
        ["git", "-C", str(work), "ls-tree", "-r", "-z", rev], capture_output=True, check=True
    )
    return done.stdout


def _stage(work: Path, path: bytes, content: bytes) -> None:
    """`path` holds `content` in the index, with no file of that name on disk."""
    blob = subprocess.run(
        ["git", "-C", str(work), "hash-object", "-w", "--stdin"],
        input=content,
        capture_output=True,
        check=True,
    ).stdout.strip()
    _git_raw(work, b"update-index", b"--add", b"--cacheinfo", b"100644," + blob + b"," + path)


def _stage_link(work: Path, path: str, target: str) -> None:
    """`path` is a submodule entry (mode 160000) in the index."""
    _git(work, "update-index", "--add", "--cacheinfo", f"160000,{target},{path}")


def _commit(work: Path, msg: str, *paths: str) -> str:
    """Stage `paths` (`-A` over the whole tree by default) and commit the index as it
    stands: an entry the index holds and the worktree does not must survive the commit."""
    _git(work, "add", "-A", "--", *(paths or (".",)))
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", msg)
    return _git(work, "rev-parse", "HEAD")


def _mirror(tmp_path: Path) -> Path:
    """A repository holding two plain source files. A name that is not UTF-8 is staged in
    the index by the one test that needs it (`_stage`)."""
    work = tmp_path / "mirror"
    (work / "src").mkdir(parents=True)
    (work / OTHER).write_text("int y;\n")
    (work / LATE).write_text("int z;\n")
    _git(work, "init", "-q")
    return work


def _file(commit: str, path: str = OTHER) -> ScipFile:
    return ScipFile(
        path=path,
        symbols=[ScipSymbol(qualified_name="a::f", line_start=1, line_end=3, doc=commit)],
        edges=[
            ScipEdge(from_qualified_name="a::f", to_qualified_name="a::g", line=2),
        ],
    )


def _world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, work: Path) -> CodeRepo:
    monkeypatch.setattr(
        repos, "repo_for_namespace", lambda org, ns: SimpleNamespace(git_dir=str(work / ".git"))
    )
    return CodeRepo(clickhouse_local.KeptCH(tmp_path / "ch", *DDL))


async def _marks(repo: CodeRepo) -> set[str]:
    return await repo.scip_stale_marks(ORG, NS, "clang")


async def test_a_file_whose_name_is_not_utf8_is_not_gone_while_the_tree_holds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The skip marks `KEY` at the first commit. The next commit changes only `OTHER`, so
    no apply names `KEY` again and the mark is asked about: `cat-file` cannot match
    `src/caf\ufffd.cc`, the tree's own name decodes back to it, and the mark stays. A
    commit that deletes the file retires it."""
    assert KEY == RAW.decode("utf-8", "replace")
    work = _mirror(tmp_path)
    _stage(work, RAW, b"int x;\n")
    first = _commit(work, "one", OTHER, LATE)
    assert RAW in _tree(work, first)
    repo = _world(tmp_path, monkeypatch, work)
    await apply_delta(repo, ORG, NS, ScipDelta(commit=first, skipped_files=[KEY]), tier="clang")
    assert await _marks(repo) == {KEY}

    (work / OTHER).write_text("int y = 2;\n")
    second = _commit(work, "touch other only", OTHER)
    assert RAW in _tree(work, second)
    await apply_delta(repo, ORG, NS, ScipDelta(commit=second, files=[_file(second)]), tier="clang")
    assert await _marks(repo) == {KEY}

    _git_raw(work, b"update-index", b"--force-remove", b"--", RAW)
    third = _commit(work, "delete the file", OTHER)
    assert RAW not in _tree(work, third)
    await apply_delta(repo, ORG, NS, ScipDelta(commit=third, files=[_file(third)]), tier="clang")
    assert await _marks(repo) == set()


async def test_a_file_that_is_gone_still_retires_and_a_failed_read_keeps_the_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ordinary path: a UTF-8 name `cat-file` does not find is gone, and a commit the
    mirror lacks keeps every mark — the tree read must not turn a failed read into one."""
    work = _mirror(tmp_path)
    first = _commit(work, "one")
    repo = _world(tmp_path, monkeypatch, work)
    await apply_delta(repo, ORG, NS, ScipDelta(commit=first, skipped_files=[OTHER]), tier="clang")
    assert await _marks(repo) == {OTHER}

    (work / OTHER).write_text("int y = 3;\n")
    second = _commit(work, "touch other")
    await apply_delta(repo, ORG, NS, ScipDelta(commit=second, files=[_file(second)]), tier="clang")
    assert await _marks(repo) == set()

    await apply_delta(repo, ORG, NS, ScipDelta(commit=first, skipped_files=[OTHER]), tier="clang")
    await apply_delta(
        repo,
        ORG,
        NS,
        ScipDelta(commit="f" * 40, files=[_file("f" * 40, LATE)]),
        tier="clang",
    )
    assert await _marks(repo) == {OTHER}


async def test_a_marked_path_holding_a_newline_is_answered_by_the_tree_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`cat-file` cannot take a name holding a line break, so the gone check could only
    keep that mark for good. The tree carries the name whole, and a delete retires it."""
    work = _mirror(tmp_path)
    (work / NEWLINE).write_text("int w;\n")
    first = _commit(work, "one")
    repo = _world(tmp_path, monkeypatch, work)
    await apply_delta(repo, ORG, NS, ScipDelta(commit=first, skipped_files=[NEWLINE]), tier="clang")
    assert await _marks(repo) == {NEWLINE}

    (work / NEWLINE).unlink()
    second = _commit(work, "delete it")
    await apply_delta(repo, ORG, NS, ScipDelta(commit=second, files=[_file(second)]), tier="clang")
    assert await _marks(repo) == set()


async def test_a_gitlink_at_a_marked_path_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source file replaced by a submodule entry is not a file at that path: `cat-file`
    answers the marked key missing and `ls-tree -r` lists the path under the entry's type,
    so a tree read that keeps every name keeps this mark too. The tree read answers blobs
    only, and the mark retires as a deletion's does — no document can ever clear it."""
    work = _mirror(tmp_path)
    (work / LINKED).write_text("int g;\n")
    first = _commit(work, "one")
    repo = _world(tmp_path, monkeypatch, work)
    await apply_delta(repo, ORG, NS, ScipDelta(commit=first, skipped_files=[LINKED]), tier="clang")
    assert await _marks(repo) == {LINKED}

    (work / LINKED).unlink()
    _stage_link(work, LINKED, first)
    second = _commit(work, "src/gone.cc is a gitlink", OTHER, LATE)
    assert b"160000 commit" in _tree(work, second)
    await apply_delta(repo, ORG, NS, ScipDelta(commit=second, files=[_file(second)]), tier="clang")
    assert await _marks(repo) == set()

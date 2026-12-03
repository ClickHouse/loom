"""A mark lives under the key the store spells its path with, and a name that is not
UTF-8 is spelled with `replace` (`src/caf\ufffd.cc`). `git cat-file` answers by bytes, so
that spelling matches nothing and a gone check that trusts it alone retires the mark of a
file the tree still holds.

The gone check (`_gone_at`) reads the tree's names decoded the same way before it calls a
marked path gone. Real git; clickhouse-local holds the state rows.
"""

from __future__ import annotations

import os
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
DDL = (
    "SET enable_quantized_codec = 1",
    clickhouse_local.ddl("code_chunks"),
    clickhouse_local.ddl("code_index_state"),
    clickhouse_local.ddl("code_symbols"),
    clickhouse_local.ddl("code_edges"),
)


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def _commit(work: Path, msg: str) -> str:
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", msg)
    return _git(work, "rev-parse", "HEAD")


def _write(work: Path, name: bytes, text: bytes) -> None:
    with open(os.fsencode(work) + b"/" + name, "wb") as fh:
        fh.write(text)


def _mirror(tmp_path: Path) -> Path:
    """A repository whose first commit holds a file named in bytes that are not UTF-8
    and a plain one."""
    work = tmp_path / "mirror"
    (work / "src").mkdir(parents=True)
    _write(work, RAW, b"int x;\n")
    _write(work, OTHER.encode(), b"int y;\n")
    _write(work, LATE.encode(), b"int z;\n")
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
    work = _mirror(tmp_path)
    first = _commit(work, "one")
    repo = _world(tmp_path, monkeypatch, work)
    await apply_delta(repo, ORG, NS, ScipDelta(commit=first, skipped_files=[KEY]), tier="clang")
    assert await _marks(repo) == {KEY}

    _write(work, OTHER.encode(), b"int y = 2;\n")
    second = _commit(work, "touch other only")
    await apply_delta(repo, ORG, NS, ScipDelta(commit=second, files=[_file(second)]), tier="clang")
    assert await _marks(repo) == {KEY}

    os.unlink(os.fsencode(work) + b"/" + RAW)
    third = _commit(work, "delete the file")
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

    _write(work, OTHER.encode(), b"int y = 3;\n")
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
    _write(work, NEWLINE.encode(), b"int w;\n")
    first = _commit(work, "one")
    repo = _world(tmp_path, monkeypatch, work)
    await apply_delta(repo, ORG, NS, ScipDelta(commit=first, skipped_files=[NEWLINE]), tier="clang")
    assert await _marks(repo) == {NEWLINE}

    os.unlink(os.fsencode(work) + b"/" + NEWLINE.encode())
    second = _commit(work, "delete it")
    await apply_delta(repo, ORG, NS, ScipDelta(commit=second, files=[_file(second)]), tier="clang")
    assert await _marks(repo) == set()

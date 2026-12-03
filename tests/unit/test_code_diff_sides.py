"""A diff's changed lines are placed on the side each one is on: a line it removes on the
old side's definitions, a line it adds on the functions of its new side, parsed as the
ingest parses them. The diffs are git's own, from a repository the test commits to."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from server.code.app.index import pr_overlay as po
from server.code.app.index.ingest_parse import parse_for_ingest
from server.code.app.index.review_brief import reversed_diff
from server.code.app.symbol import impact
from server.code.app.symbol.diff import (
    _parse_unified_diff_full,
    _touched_rows_for_diff,
    unmapped_lines,
)

ORG, NS = "o", "n"

PY_SHORT = 'import os\n\n\ndef main():\n    print("a")\n'
# `main` gains a statement and the module a constant below it
PY_LONG = 'import os\n\n\ndef main():\n    print("a")\n    print("b")\n\n\nRETRIES = 3\n'
CPP_SHORT = "int f()\n{\n    int a = 1;\n    return a + 1;\n}\n"
# `f` returns another value, and a global and a function follow it
CPP_LONG = (
    "int f()\n{\n    int a = 1;\n    return a;\n}\n\nint counter = 0;\n\n"
    "int g()\n{\n    return 2;\n}\n"
)
K_BASE = "int k()\n{\n    return 1;\n}\n"
# a registration above the signature it changes, which names `k`
K_HEAD = "static const bool warm = k();\nint k(int step)\n{\n    return 1;\n}\n"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
            "HOME": str(cwd),
            "PATH": "/usr/bin:/bin",
        },
    ).stdout


def _commits(tmp: Path, path: str, before: str, after: str) -> tuple[str, str, str, str]:
    """(git dir, the first commit, the second, git's diff between them) of a repository
    whose two commits hold `before` and then `after` at `path`."""
    _git(tmp, "init", "-q", "-b", "master")
    (tmp / path).parent.mkdir(parents=True, exist_ok=True)
    (tmp / path).write_text(before)
    _git(tmp, "add", path)
    _git(tmp, "commit", "-q", "-m", "before")
    first = _git(tmp, "rev-parse", "HEAD").strip()
    (tmp / path).write_text(after)
    _git(tmp, "commit", "-qam", "after")
    second = _git(tmp, "rev-parse", "HEAD").strip()
    return str(tmp / ".git"), first, second, _git(tmp, "diff", "--no-renames", first, second)


def _rows(path: str, source: str) -> list[dict[str, Any]]:
    """The definition rows the index holds of `source` at `path`."""
    pf, error = parse_for_ingest(path, source.encode())
    assert pf is not None and not error
    return [
        {
            "symbol_id": f"s-{s.qualified_name}",
            "path": path,
            "qualified_name": s.qualified_name,
            "start_line": s.start_line,
            "end_line": s.end_line,
            "kind": s.kind,
            "tier": "treesitter",
        }
        for s in pf.symbols
        if s.kind in ("function", "method", "class")
    ]


async def _open(path: str, base: str, head: str, diff: str) -> tuple[Any, list[str]]:
    """An open PR: its diff mapped on the index rows of its base, the lines it adds on the
    functions its overlay parsed at its head, those it adds among them. (the lines it
    places in no function, the touched rows' names)"""
    rows = _rows(path, base)
    _, _, changes = _parse_unified_diff_full(diff)
    pf, _ = parse_for_ingest(path, head.encode())
    indexed = {r["qualified_name"] for r in rows}
    overlay = po.PrOverlay(
        pr_number=7,
        head_sha="h" * 40,
        symbols=po.classify_symbols(list(pf.symbols), indexed, []),
        parsed=[path],
    )
    new_side, unread = await impact._new_side(ORG, NS, changes, rows, overlay, "")
    assert unread == []
    touched, _, _ = _touched_rows_for_diff(rows, changes, new_side=new_side)
    missed = unmapped_lines(rows, changes, new_side=new_side)
    return missed.get(path, []), [t["qualified_name"] for t in touched]


def _mirror(monkeypatch: pytest.MonkeyPatch, git_dir: str) -> None:
    """The namespace's mirror is `git_dir`."""
    from server.code.app.index import mirrors
    from server.code.domain.index import repos

    async def history_dir(cfg: Any) -> tuple[str, str]:
        return git_dir, ""

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: object())
    monkeypatch.setattr(mirrors, "history_dir", history_dir)


async def _merged(
    monkeypatch: pytest.MonkeyPatch, git_dir: str, parent: str, path: str, merge: str, diff: str
) -> tuple[Any, list[str]]:
    """A merged PR: its diff reversed, mapped on the index rows of the merge commit, the
    lines it adds on the functions `code.impact` parses at its parent in the mirror."""
    _mirror(monkeypatch, git_dir)
    rows = _rows(path, merge)
    _, _, changes = _parse_unified_diff_full(reversed_diff(diff))
    new_side, unread = await impact._new_side(ORG, NS, changes, rows, None, parent)
    assert unread == []
    touched, _, _ = _touched_rows_for_diff(rows, changes, new_side=new_side)
    missed = unmapped_lines(rows, changes, new_side=new_side)
    return missed.get(path, []), [t["qualified_name"] for t in touched]


async def test_an_open_prs_module_line_below_its_tail_append_is_in_no_function(
    tmp_path: Path,
) -> None:
    """The PR appends a statement to `main` and a constant below it: git writes both as
    one run after `main`'s last line. At the head `main` ends at the statement, so the
    constant is in no function."""
    _, _, _, diff = _commits(tmp_path, "src/m.py", PY_SHORT, PY_LONG)
    assert "@@ -3,3 +3,7 @@" in diff
    assert await _open("src/m.py", PY_SHORT, PY_LONG, diff) == (
        [(9, 9, "added")],
        ["src.m::main"],
    )


async def test_a_merged_prs_deleted_module_line_is_in_no_function(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The merged PR deletes that statement and constant. Read from the merge commit the
    diff adds them back, and at the parent `main` holds the statement alone."""
    git_dir, parent, merge, diff = _commits(tmp_path, "src/m.py", PY_LONG, PY_SHORT)
    assert await _merged(monkeypatch, git_dir, parent, "src/m.py", PY_SHORT, diff) == (
        [(9, 9, "added")],
        ["src.m::main"],
    )


async def test_a_merged_prs_deleted_function_explains_none_of_its_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The merged PR changes `f`'s last statement and deletes the global and the function
    below it. Git aligns `g`'s closing brace with `f`'s, so read from the merge commit one
    block replaces `f`'s statement with `f`'s tail, the global and `g`. At the parent `f`
    holds its tail; `g` is a function the merge commit does not hold, which explains
    nothing, so the global and `g`'s lines are in no function."""
    git_dir, parent, merge, diff = _commits(tmp_path, "src/f.cpp", CPP_LONG, CPP_SHORT)
    assert "-    return 2;\n+    return a + 1;\n }" in diff
    missed, touched = await _merged(monkeypatch, git_dir, parent, "src/f.cpp", CPP_SHORT, diff)
    assert (missed, touched) == (
        [(7, 7, "added"), (9, 9, "added"), (10, 10, "added"), (11, 11, "added")],
        ["f"],
    )


async def test_an_open_prs_added_function_holds_its_lines(tmp_path: Path) -> None:
    """The open PR does the reverse: it changes `f`'s statement and adds the global and
    `g`. At its head `g` is a function, which holds its lines; the global is in none."""
    _, _, _, diff = _commits(tmp_path, "src/f.cpp", CPP_SHORT, CPP_LONG)
    assert "-    return a + 1;\n+    return a;\n+}" in diff
    assert await _open("src/f.cpp", CPP_SHORT, CPP_LONG, diff) == ([(7, 7, "added")], ["f"])


async def test_a_line_above_a_changed_signature_that_names_its_function_is_in_none(
    tmp_path: Path,
) -> None:
    """The block that replaces `k`'s signature adds a registration that calls `k` above
    it. At the head `k` starts at the signature, so the registration is in no function."""
    _, _, _, diff = _commits(tmp_path, "src/k.cpp", K_BASE, K_HEAD)
    assert "-int k()\n+static const bool warm = k();\n+int k(int step)" in diff
    assert await _open("src/k.cpp", K_BASE, K_HEAD, diff) == ([(1, 1, "added")], ["k"])


async def test_a_new_side_not_read_places_no_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A changed source file the overlay did not parse, or one `code.impact` cannot read
    at the new side's commit (past the ingest's size cap, absent from the mirror), is
    named unread, and every line the diff adds there is in no function."""
    from server.settings import settings

    git_dir, parent, _, diff = _commits(tmp_path, "src/m.py", PY_LONG, PY_SHORT)
    rows = _rows("src/m.py", PY_SHORT)
    _, _, changes = _parse_unified_diff_full(reversed_diff(diff))
    overlay = po.PrOverlay(pr_number=7, head_sha="h" * 40)
    assert await impact._new_side(ORG, NS, changes, rows, overlay, "") == ({}, ["src/m.py"])
    _mirror(monkeypatch, git_dir)
    assert await impact._new_side(ORG, NS, changes, rows, None, "0" * 40) == ({}, ["src/m.py"])
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 8)
    assert await impact._new_side(ORG, NS, changes, rows, None, parent) == ({}, ["src/m.py"])
    missed = unmapped_lines(rows, changes, new_side={})
    assert missed["src/m.py"] == [(6, 6, "added"), (9, 9, "added")]


def test_placing_a_run_of_alternating_lines_costs_time_linear_in_it() -> None:
    """One hunk of n lines that alternate between context and an inserted line, in a file
    the index holds no definition of: each line is placed by bisection, once."""
    from tests.unit.code_fixtures import grows_linearly

    def run(n: int) -> None:
        body = "".join(" x\n+y\n" for _ in range(n // 2))
        diff = f"--- a/src/a.cpp\n+++ b/src/a.cpp\n@@ -1,{n // 2} +1,{n} @@\n{body}"
        _, _, changes = _parse_unified_diff_full(diff)
        assert len(unmapped_lines([], changes, new_side={"src/a.cpp": []})["src/a.cpp"]) == n // 2

    grows_linearly(run, 7_500, 30_000)


@pytest.mark.parametrize("path", ['src/say"hi".cpp', "src/a\tb.cpp"])
async def test_a_drifted_path_git_would_quote_is_named(tmp_path: Path, path: str) -> None:
    """A changed file whose path holds a quote or a tab differs between the diff's old
    side and the commit the rows are at: the drift read takes git's names unquoted."""
    from server.code.app.index.review_brief_build import _drift

    git_dir, first, second, _ = _commits(tmp_path, path, "int a;\n", "int b;\n")
    assert await _drift(git_dir, first, second, [path], ("src/",)) == ((path,), "")

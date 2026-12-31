"""A review comment is placed on the definition holding its line at the commit it was
made on, and the reads match that definition at the indexed head."""

from __future__ import annotations

import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.clients.github import ReviewComment, parse_review_comment
from server.code.app.index import gitrepo, mirrors, packs, review_placement
from server.code.app.index.pr_reviews import reviews_for
from server.code.store.index import CodeRepo
from server.code.store.pr_reviews_rows import review_rows
from tests.unit import clickhouse_local

AT = datetime(2020, 1, 2, 3, 4, 5)
BODY = "retry() must not swallow the timeout, raise it instead"
FIRST = "class Client:\n    def retry(self):\n        pass\n\n\ndef retry():\n    pass\n"


def _payload(**over: Any) -> dict[str, Any]:
    return {
        "id": 1,
        "path": "svc/a.py",
        "line": None,
        "commit_id": "b" * 40,
        "original_line": 3,
        "original_commit_id": "a" * 40,
        "side": "RIGHT",
        "user": {"login": "ana"},
        "body": BODY,
        **over,
    }


def test_the_original_line_goes_with_the_original_commit() -> None:
    c = parse_review_comment(_payload(line=9))
    assert c is not None
    assert (c.original_commit_id, c.original_line, c.symbol) == ("a" * 40, 3, "")
    left = parse_review_comment(_payload(side="LEFT"))
    assert left is not None and left.original_line == 0


def _git(cwd: Path, *args: str) -> str:
    argv = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args]
    return subprocess.run(argv, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, source: str) -> str:
    (repo / "svc").mkdir(exist_ok=True)
    (repo / "svc" / "a.py").write_text(source)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "c")
    return _git(repo, "rev-parse", "HEAD")


class _Mirror:
    """An upstream repository with pull request heads, and a mirror holding its main."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.upstream = root / "upstream"
        self.upstream.mkdir()
        _git(self.upstream, "init", "-qb", "main")
        _commit(self.upstream, "x = 1\n")
        _git(root, "clone", "-q", "--bare", "--no-local", str(self.upstream), "mirror")
        self.git_dir = str(root / "mirror")
        self.cfg = SimpleNamespace(
            org="o",
            namespace="n",
            label="o/n",
            repo="o/r",
            source="settings",
            git_fetch_pr_heads=True,
            git_remote=str(self.upstream),
            github_token="",
            git_proxy_identity="",
        )
        self.fetches: list[list[int]] = []
        fetch = gitrepo.fetch_pull_heads

        async def dir_on_disk(cfg: Any) -> str:
            return self.git_dir

        async def fetch_pull_heads(git_dir: str, remote: str, numbers: Any, **kw: Any) -> int:
            self.fetches.append(list(numbers))
            return await fetch(git_dir, remote, numbers, **kw)

        monkeypatch.setattr(mirrors, "dir_on_disk", dir_on_disk)
        monkeypatch.setattr(gitrepo, "fetch_pull_heads", fetch_pull_heads)

    def pull(self, number: int, source: str) -> str:
        """A branch off main holding `source`, published as the head of pull `number`."""
        _git(self.upstream, "checkout", "-qB", f"pull-{number}", "main")
        sha = _commit(self.upstream, source)
        _git(self.upstream, "update-ref", f"refs/pull/{number}/head", sha)
        _git(self.upstream, "checkout", "-q", "main")
        return sha


def _comment(cid: int, sha: str, line: int) -> ReviewComment:
    return ReviewComment(
        cid,
        "svc/a.py",
        line,
        "ana",
        False,
        BODY,
        0,
        AT,
        original_commit_id=sha,
        original_line=line,
    )


async def test_a_comment_is_placed_at_its_commit_fetched_with_the_pull_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    sha = mirror.pull(7, FIRST)
    method, function = _comment(1, sha, 3), _comment(2, sha, 7)
    await review_placement.place_comments(mirror.cfg, {7: [method, function]})
    assert method.symbol == "svc.a::Client::retry"
    assert function.symbol == "svc.a::retry"
    assert mirror.fetches == [[7, 7]]


async def test_a_comment_on_a_force_pushed_commit_is_stored_on_its_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    gone = mirror.pull(7, FIRST)
    mirror.pull(7, "def other():\n    pass\n")
    c = _comment(1, gone, 3)
    await review_placement.place_comments(mirror.cfg, {7: [c]})
    assert c.symbol == "" and mirror.fetches == [[7]]
    [row] = review_rows("o", "n", 7, [c])
    assert (row["original_commit_id"], row["original_line"], row["symbol"]) == (gone, 3, "")


async def test_a_failed_fetch_keeps_the_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    held = _comment(1, _commit(mirror.upstream, FIRST), 7)
    _git(mirror.upstream, "push", "-q", mirror.git_dir, "main")
    lost = _comment(2, "c" * 40, 3)
    await review_placement.place_comments(mirror.cfg, {99: [lost], 7: [held]})
    assert mirror.fetches == [[99]]
    assert (held.symbol, lost.symbol) == ("svc.a::retry", "")


class _Index:
    """The indexed head: `files` path -> live, `defs` (path, qualified name, start, end)."""

    def __init__(
        self,
        files: dict[str, bool],
        defs: list[tuple[str, str, int, int]],
        comments: list[dict[str, Any]] | None = None,
    ) -> None:
        self.files, self.defs, self.comments = files, defs, comments or []
        self.broken = False

    async def paths_indexed(self, org: str, ns: str, paths: list[str]) -> dict[str, bool]:
        if self.broken:
            raise RuntimeError("index down")
        return {p: self.files[p] for p in paths if p in self.files}

    async def functions_for_paths(
        self, org: str, ns: str, paths: list[str], **_: Any
    ) -> list[dict[str, Any]]:
        if self.broken:
            raise RuntimeError("index down")
        return [
            {"path": p, "qualified_name": q, "start_line": s, "end_line": e}
            for p, q, s, e in self.defs
            if p in paths
        ]

    async def review_comments_for(
        self, org: str, ns: str, paths: list[str], **_: Any
    ) -> list[dict[str, Any]]:
        return list(self.comments)


def _row(pr: int, path: str, symbol: str) -> dict[str, Any]:
    return {
        "pr_number": pr,
        "path": path,
        "symbol": symbol,
        "line": 40,
        "author": "ana",
        "body": BODY,
    }


async def _lines(index: _Index) -> list[str]:
    rows = await packs._reviews_for(index, "o", "n", ["a.py"], exclude_pr=0)
    return [
        line.split(" — ")[0] + " " + line.rsplit("(", 1)[1]
        for line in packs.render_review_lines(rows)
    ]


async def test_a_deleted_definition_leaves_its_place_to_an_older_comment() -> None:
    index = _Index(
        {"a.py": True},
        [("a.py", "a::kept", 1, 9)],
        [_row(2, "a.py", "a::deleted"), _row(1, "a.py", "a::kept")],
    )
    assert await _lines(index) == ["- a.py:a::kept #1, @ana)"]


async def test_the_cap_counts_only_the_comments_kept() -> None:
    dead = [_row(100 + i, f"d{i}.py", "gone") for i in range(5)]
    live = [_row(i, f"l{i}.py", "") for i in range(6)]
    index = _Index({f"d{i}.py": True for i in range(5)}, [], dead + live)
    assert [x.split()[1] for x in await _lines(index)] == [f"l{i}.py" for i in range(5)]


async def test_a_deleted_file_drops_and_a_file_never_indexed_names_its_path() -> None:
    index = _Index(
        {"deleted.py": False},
        [],
        [_row(2, "deleted.py", "f"), _row(1, "never.py", "f")],
    )
    assert await _lines(index) == ["- never.py #1, @ana)"]


async def test_an_unread_index_drops_no_comment() -> None:
    index = _Index({"a.py": True}, [], [_row(2, "a.py", "a::deleted"), _row(1, "b.py", "")])
    index.broken = True
    assert await _lines(index) == ["- a.py #2, @ana)", "- b.py #1, @ana)"]


async def test_a_ranged_read_matches_the_definitions_of_the_range() -> None:
    index = _Index({"a.py": True}, [("a.py", "a::A", 1, 30), ("a.py", "a::A::f", 10, 20)])
    seen: list[Any] = []

    async def review_comments_on_prs(*_: Any, **kw: Any) -> list[dict[str, Any]]:
        seen.append(kw["within"])
        return []

    index.review_comments_on_prs = review_comments_on_prs  # type: ignore[attr-defined]
    await reviews_for(index, "o", "n", [1], ["a.py"], per_pr=3, lines=(12, 14))
    await reviews_for(index, "o", "n", [1], ["a.py"], per_pr=3)
    index.broken = True
    await reviews_for(index, "o", "n", [1], ["a.py"], per_pr=3, lines=(12, 14))
    assert seen == [[("a.py", "a::A::f")], None, []]


# ---- the reads on real SQL ------------------------------------------------------


def _reviews_table(*rows: str) -> CodeRepo:
    tables = ("code_pr_reviews", "code_files", "code_symbols", "code_pr_history")
    return CodeRepo(
        clickhouse_local.LocalCH(
            *(clickhouse_local.ddl(t) for t in (*tables, "code_index_state")), *rows
        )
    )


def _stored(cid: int, path: str, symbol: str) -> str:
    return (
        "INSERT INTO loom.code_pr_reviews (org, namespace, pr_number, comment_id, path, line, "
        f"symbol, author, body, comment_created_at) VALUES ('o', 'n', {cid}, {cid}, '{path}', 40, "
        f"'{symbol}', 'ana', '{BODY}', toDateTime('2020-01-01 00:00:00') + {cid})"
    )


def _file(path: str, deleted: bool = False) -> str:
    gone = "now()" if deleted else "NULL"
    return (
        "INSERT INTO loom.code_files (org, namespace, path, tombstoned_at) "
        f"VALUES ('o', 'n', '{path}', {gone})"
    )


def _symbol(path: str, name: str, start: int, end: int) -> str:
    return (
        "INSERT INTO loom.code_symbols (org, namespace, path, symbol_id, qualified_name, name, "
        f"kind, tier, start_line, end_line) VALUES ('o', 'n', '{path}', '{name}', '{name}', "
        f"'{name}', 'function', 'treesitter', {start}, {end})"
    )


async def test_the_pack_reads_past_any_number_of_comments_on_deleted_definitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(packs, "_REVIEW_ROWS", 5)  # one row for each (path, symbol) here
    repo = _reviews_table(
        _file("a.py"),
        _file("gone.py", deleted=True),
        _symbol("a.py", "a::kept", 1, 9),
        _stored(1, "a.py", "a::kept"),
        *(_stored(100 + i, "a.py", "a::deleted") for i in range(40)),
        _stored(2, "gone.py", "gone::f"),
        _stored(3, "never.py", "never::f"),
        _stored(4, "old.py", ""),
    )
    paths = ["a.py", "gone.py", "never.py", "old.py"]
    rows = await packs._reviews_for(repo, "o", "n", paths, exclude_pr=0)
    assert [line.split(" — ")[0] for line in packs.render_review_lines(rows)] == [
        "- old.py",
        "- never.py",
        "- a.py:a::kept",
    ]


async def test_a_ranged_read_counts_the_file_and_shows_the_range() -> None:
    repo = _reviews_table(
        _symbol("a.py", "a::f", 1, 9),
        _symbol("a.py", "a::g", 20, 30),
        _stored(1, "a.py", "a::f"),
        _stored(2, "a.py", "a::g"),
        _stored(3, "a.py", ""),
    )
    got = await reviews_for(repo, "o", "n", [1, 2, 3], ["a.py"], per_pr=3, lines=(22, 24))
    assert got is not None
    assert {n: (len(shown), count) for n, (shown, count) in got.items()} == {
        1: (0, 1),
        2: (1, 1),
        3: (0, 1),
    }

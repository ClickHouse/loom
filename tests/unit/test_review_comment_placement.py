"""A review comment is placed on the definition holding its line at the commit it was
made on, and the reads match that definition at the indexed head."""

from __future__ import annotations

import subprocess
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.clients.github import ReviewComment, parse_review_comment
from server.code.app.index import gitrepo, mirrors, packs, review_placement
from server.code.app.index.pr_overlay import parse_symbols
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


def _commit(repo: Path, source: str, path: str = "svc/a.py") -> str:
    (repo / path).parent.mkdir(exist_ok=True)
    (repo / path).write_text(source)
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

    def pull(self, number: int, source: str, path: str = "svc/a.py") -> str:
        """A branch off main holding `source`, published as the head of pull `number`."""
        _git(self.upstream, "checkout", "-qB", f"pull-{number}", "main")
        sha = _commit(self.upstream, source, path)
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
            {"path": p, "qualified_name": q, "symbol_id": q, "start_line": s, "end_line": e}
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
    assert seen == [[("a.py", "a::A::f", ""), ("a.py", "a::A::f", "a::A::f")], None, []]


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


def _file(path: str, deleted: bool = False, error: str = "") -> str:
    gone = "now()" if deleted else "NULL"
    return (
        "INSERT INTO loom.code_files (org, namespace, path, tombstoned_at, index_error) "
        f"VALUES ('o', 'n', '{path}', {gone}, '{error}')"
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


async def test_a_file_the_index_could_not_read_keeps_its_comment_and_a_deleted_one_drops() -> None:
    oversized = "skipped: 9 bytes > code_ingest_max_file_bytes (1)"
    repo = _reviews_table(
        _file("big.py", error=oversized),
        _file("gone.py", deleted=True, error=oversized),
        _stored(1, "big.py", "big::kept"),
        _stored(2, "gone.py", "gone::f"),
    )
    rows = await packs._reviews_for(repo, "o", "n", ["big.py", "gone.py"], exclude_pr=0)
    assert [line.split(" — ")[0] for line in packs.render_review_lines(rows)] == ["- big.py"]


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


# ---- overloads: one qualified name, two definitions -----------------------------

_F_INT = "int f(int a)\n{\n    return a;\n}\n"
_F_DOUBLE = "int f(double a)\n{\n    return 2;\n}\n"
_CPP = "src/o.cpp"


async def _head_of(source: str, path: str) -> list[str]:
    """The index rows of a head holding `source` at `path`, parsed as the ingest does."""
    parsed = await parse_symbols("o", "n", path, source.encode(), time.monotonic() + 30)
    assert parsed is not None and not parsed.degraded
    return [_file(path)] + [
        "INSERT INTO loom.code_symbols (org, namespace, path, symbol_id, qualified_name, "
        f"name, signature, kind, tier, start_line, end_line) VALUES ('o', 'n', '{path}', "
        f"'{s.id}', '{s.qualified_name}', '{s.name}', '{s.signature}', '{s.kind}', "
        f"'treesitter', {s.start_line}, {s.end_line})"
        for s in parsed.symbols
    ]


def _inserted(row: dict[str, Any]) -> str:
    """One stored review row as SQL."""
    kept = {k: v for k, v in row.items() if k not in ("tombstoned_at", "version")}
    values = ", ".join(
        f"'{v:%Y-%m-%d %H:%M:%S}'" if isinstance(v, datetime) else repr(v) for v in kept.values()
    )
    values = values.replace("False", "false").replace("True", "true")
    return f"INSERT INTO loom.code_pr_reviews ({', '.join(kept)}) VALUES ({values})"


async def test_a_deleted_overload_takes_its_comment_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    sha = mirror.pull(7, f"{_F_INT}\n{_F_DOUBLE}", _CPP)
    on_int, on_double = _comment(1, sha, 3), _comment(2, sha, 8)
    on_int.path = on_double.path = _CPP
    on_int.author, on_double.author = "on_int", "on_double"
    await review_placement.place_comments(mirror.cfg, {7: [on_int, on_double]})
    repo = _reviews_table(
        *await _head_of(_F_INT, _CPP),
        *(_inserted(row) for row in review_rows("o", "n", 7, [on_int, on_double])),
    )
    pack = await packs._reviews_for(repo, "o", "n", [_CPP], exclude_pr=0)
    assert [r["author"] for r in pack] == ["on_int"]
    ranged = await reviews_for(repo, "o", "n", [7], [_CPP], per_pr=3, lines=(1, 4))
    assert ranged is not None
    shown, count = ranged[7]
    assert ([r["reviewer"] for r in shown], count) == (["on_int"], 2)
    # at the commit both were made on, the second overload's lines are its own
    then = (mirror.cfg, mirror.git_dir, sha)
    past = await reviews_for(repo, "o", "n", [7], [_CPP], per_pr=3, lines=(6, 9), at=then)
    assert past is not None and [r["reviewer"] for r in past[7][0]] == ["on_double"]


@pytest.mark.parametrize(
    ("made_on", "head", "shown"),
    [
        (f"{_F_INT}\n{_F_DOUBLE}", f"{_F_INT}\n{_F_DOUBLE}", ["on_double", "on_int"]),
        (_F_INT, "int f(long a)\n{\n    return 1;\n}\n", ["on_int"]),
    ],
    ids=["both-overloads-kept", "lone-signature-changed"],
)
async def test_a_signature_counts_only_where_it_tells_definitions_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, made_on: str, head: str, shown: list[str]
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    sha = mirror.pull(7, made_on, _CPP)
    comments = [_comment(1, sha, 3)]
    comments[0].author = "on_int"
    if "double" in made_on:
        comments.append(_comment(2, sha, 8))
        comments[1].author = "on_double"
    for c in comments:
        c.path = _CPP
    await review_placement.place_comments(mirror.cfg, {7: comments})
    repo = _reviews_table(
        *await _head_of(head, _CPP),
        *(_inserted(row) for row in review_rows("o", "n", 7, comments)),
    )
    pack = await packs._reviews_for(repo, "o", "n", [_CPP], exclude_pr=0)
    assert [r["author"] for r in pack] == shown


async def _placed(
    mirror: _Mirror, pull: int, source: str, path: str, line: int, author: str
) -> ReviewComment:
    """A comment on `line` of `source`, the head of pull `pull`, placed."""
    c = _comment(pull, mirror.pull(pull, source, path), line)
    c.path, c.author = path, author
    await review_placement.place_comments(mirror.cfg, {pull: [c]})
    return c


async def _shown(repo: CodeRepo, path: str, lines: tuple[int, int]) -> tuple[list[str], int]:
    """(the reviewers shown, the count on the file) of pull 7 for a ranged read."""
    got = await reviews_for(repo, "o", "n", [7], [path], per_pr=3, lines=lines)
    assert got is not None
    shown, count = got[7]
    return [r["reviewer"] for r in shown], count


@pytest.mark.parametrize(
    ("head", "on_int_lines", "on_double_lines"),
    [
        (f"{_F_INT}\n{_F_DOUBLE}", (1, 4), (6, 9)),
        (f"{_F_DOUBLE}\n{_F_INT}", (6, 9), (1, 4)),
    ],
    ids=["added-after", "added-before"],
)
async def test_a_new_overload_does_not_inherit_a_comment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    head: str,
    on_int_lines: tuple[int, int],
    on_double_lines: tuple[int, int],
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    c = await _placed(mirror, 7, _F_INT, _CPP, 3, "on_int")
    repo = _reviews_table(
        *await _head_of(head, _CPP), *map(_inserted, review_rows("o", "n", 7, [c]))
    )
    assert await _shown(repo, _CPP, on_int_lines) == (["on_int"], 1)
    assert await _shown(repo, _CPP, on_double_lines) == ([], 1)
    pack = await packs._reviews_for(repo, "o", "n", [_CPP], exclude_pr=0)
    assert [r["author"] for r in pack] == ["on_int"]


async def test_a_new_overload_in_java_does_not_inherit_a_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "src/C.java"
    one = "class C {\n    int f(int a) {\n        return a;\n    }\n}\n"
    two = one[:-2] + "\n    int f(double a) {\n        return 2;\n    }\n}\n"
    mirror = _Mirror(tmp_path, monkeypatch)
    c = await _placed(mirror, 7, one, path, 3, "on_int")
    repo = _reviews_table(
        *await _head_of(two, path), *map(_inserted, review_rows("o", "n", 7, [c]))
    )
    assert await _shown(repo, path, (2, 4)) == (["on_int"], 1)
    assert await _shown(repo, path, (6, 8)) == ([], 1)


async def test_a_new_signature_beside_a_new_overload_leaves_the_comment_on_neither(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    c = await _placed(mirror, 7, _F_INT, _CPP, 3, "on_int")
    head = f"{_F_INT.replace('int a', 'long a')}\n{_F_DOUBLE}"
    repo = _reviews_table(
        *await _head_of(head, _CPP), *map(_inserted, review_rows("o", "n", 7, [c]))
    )
    assert await _shown(repo, _CPP, (1, 4)) == ([], 1)
    assert await _shown(repo, _CPP, (6, 9)) == ([], 1)
    assert await packs._reviews_for(repo, "o", "n", [_CPP], exclude_pr=0) == []


async def test_the_pack_keeps_the_newest_comment_of_a_definition_across_signatures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    old = await _placed(mirror, 7, _F_INT, _CPP, 3, "old")
    changed = _F_INT.replace("int a", "long a")
    new = await _placed(mirror, 8, changed, _CPP, 3, "new")
    new.created_at = AT.replace(year=2021)
    repo = _reviews_table(
        *await _head_of(changed, _CPP),
        *map(_inserted, review_rows("o", "n", 7, [old])),
        *map(_inserted, review_rows("o", "n", 8, [new])),
    )
    pack = await packs._reviews_for(repo, "o", "n", [_CPP], exclude_pr=0)
    assert [r["author"] for r in pack] == ["new"]
    assert await _shown(repo, _CPP, (1, 4)) == (["old"], 1)


@pytest.mark.parametrize(
    ("head", "shown"),
    [(_F_INT, ["ana"]), (f"{_F_INT}\n{_F_DOUBLE}", [])],
    ids=["one-definition", "overloads"],
)
async def test_a_comment_stored_without_an_id_is_on_no_overload(
    head: str, shown: list[str]
) -> None:
    parsed = await parse_symbols("o", "n", _CPP, head.encode(), time.monotonic() + 30)
    assert parsed is not None
    name = parsed.symbols[0].qualified_name
    repo = _reviews_table(*await _head_of(head, _CPP), _stored(7, _CPP, name))
    assert await _shown(repo, _CPP, (1, 4)) == (shown, 1)
    pack = await packs._reviews_for(repo, "o", "n", [_CPP], exclude_pr=0)
    assert [r["author"] for r in pack] == shown


async def test_a_body_less_overload_counts_as_another_signature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    declared = "struct S {\n    virtual int f(int a) = 0;\n"
    both = declared + "    int f(double a) { return 2; }\n};\n"
    mirror = _Mirror(tmp_path, monkeypatch)
    c = await _placed(mirror, 7, both, _CPP, 3, "on_double")
    repo = _reviews_table(
        *await _head_of(declared + "};\n", _CPP),
        *map(_inserted, review_rows("o", "n", 7, [c])),
    )
    assert await packs._reviews_for(repo, "o", "n", [_CPP], exclude_pr=0) == []
    assert await _shown(repo, _CPP, (2, 2)) == ([], 1)


@pytest.mark.parametrize(
    ("path", "source", "name"),
    [
        (_CPP, "struct S {\n    virtual int f(int a) = 0;\n};\n", "S::f"),
        ("svc/a.py", "class P:\n    def f(self) -> int: ...\n", "P::f"),
    ],
    ids=["pure-virtual", "python-stub"],
)
async def test_a_comment_on_a_body_less_declaration_is_read_on_its_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, source: str, name: str
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    c = await _placed(mirror, 7, source, path, 2, "on_f")
    assert c.symbol.endswith(name)
    repo = _reviews_table(
        *await _head_of(source, path), *map(_inserted, review_rows("o", "n", 7, [c]))
    )
    assert await _shown(repo, path, (2, 2)) == (["on_f"], 1)
    at_commit = await review_placement.definitions_in_range_at(
        mirror.cfg, mirror.git_dir, c.original_commit_id, [path], (2, 2)
    )
    at_index = await review_placement.definitions_in_range(repo, "o", "n", [path], (2, 2))
    assert at_commit == at_index


async def test_of_comments_left_in_one_second_the_newer_id_comes_first() -> None:
    first, second = _comment(1, "a" * 40, 3), _comment(2, "a" * 40, 3)
    first.author, second.author = "first", "second"
    # the newer one written first: without a tie-break the older one comes back
    repo = _reviews_table(*map(_inserted, review_rows("o", "n", 7, [second, first])))
    rows = await repo.review_comments_for("o", "n", ["svc/a.py"], newest_per_definition=True)
    assert [r["author"] for r in rows] == ["second"]


@pytest.mark.parametrize(
    ("source", "name"),
    [
        ("struct S { void f() {} };\n", "S::f"),
        ("struct A { struct B { void f() {} }; };\n", "A::B::f"),
        ("struct S { void f(int) {} void f(double) {} };\n", "S::f"),
        ("struct S { void f(double) {} void f(int) {} };\n", "S::f"),
    ],
    ids=["member", "nested-member", "overloads", "overloads-reversed"],
)
async def test_definitions_on_the_same_lines_are_read_alike_at_the_commit_and_the_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, name: str
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    c = await _placed(mirror, 7, source, _CPP, 1, "on_f")
    assert c.symbol == name
    repo = _reviews_table(
        *await _head_of(source, _CPP), *map(_inserted, review_rows("o", "n", 7, [c]))
    )
    assert await _shown(repo, _CPP, (1, 1)) == (["on_f"], 1)
    at = (mirror.cfg, mirror.git_dir, c.original_commit_id)
    got = await reviews_for(repo, "o", "n", [7], [_CPP], per_pr=3, lines=(1, 1), at=at)
    assert got is not None
    assert [r["reviewer"] for r in got[7][0]] == ["on_f"]

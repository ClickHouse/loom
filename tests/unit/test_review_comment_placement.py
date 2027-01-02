"""A review comment is placed on the definition holding its line at the commit it was
made on, and the reads match that definition at the indexed head."""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.binding import bind_query

from server.clients.github import ReviewComment, parse_review_comment
from server.code.app.index import gitrepo, mirror_locks, mirrors, packs, review_placement
from server.code.app.index.ingest_parse import parse_with_outcome
from server.code.app.index.pr_overlay import parse_symbols
from server.code.app.index.pr_reviews import reviews_for
from server.code.domain.extract.chunker import chunk_file
from server.code.store.index import CodeRepo
from server.code.store.pr_reviews_rows import review_rows
from server.core.ch import sequential_reads_active
from server.embedding.embedder import served_model_label
from server.settings import settings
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


def _merged_head(mirror: _Mirror, number: int, source: str, path: str = "svc/a.py") -> str:
    """`mirror.pull`, and the commit in the mirror as the indexed head's is."""
    sha = mirror.pull(number, source, path)
    _git(Path(mirror.git_dir), "fetch", "-q", str(mirror.upstream), f"refs/pull/{number}/head")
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


def _held_and_lost(mirror: _Mirror) -> tuple[ReviewComment, ReviewComment]:
    """A comment on a commit the mirror holds and one on a pull head it lacks."""
    held = _comment(1, _commit(mirror.upstream, FIRST), 7)
    _git(mirror.upstream, "push", "-q", mirror.git_dir, "main")
    return held, _comment(2, mirror.pull(7, f"# pull 7\n{FIRST}"), 8)


def _fetch_lock(mirror: _Mirror) -> int:
    """The mirror's fetch lock, taken as another writer of the host takes it."""
    fd = mirror_locks.try_lock(mirror_locks.fetch_lock_path(mirror.git_dir))
    assert fd is not None
    return fd


async def test_the_fetch_for_a_comment_holds_the_mirrors_fetch_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    sha = mirror.pull(7, FIRST)
    held: list[bool] = []
    fetch = gitrepo.fetch_pull_heads

    async def probe(git_dir: str, remote: str, numbers: Any, **kw: Any) -> int:
        fd = mirror_locks.try_lock(mirror_locks.fetch_lock_path(git_dir))
        held.append(fd is None)
        if fd is not None:
            os.close(fd)
        return await fetch(git_dir, remote, numbers, **kw)

    monkeypatch.setattr(gitrepo, "fetch_pull_heads", probe)
    c = _comment(1, sha, 7)
    await review_placement.place_comments(mirror.cfg, {7: [c]})
    assert held == [True] and c.symbol == "svc.a::retry"


async def test_a_commit_fetched_while_waiting_for_the_lock_is_not_fetched_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    sha = mirror.pull(7, FIRST)
    looked = asyncio.Event()
    missing = gitrepo.missing_commits

    async def seen(git_dir: str, shas: list[str], **kw: Any) -> list[str]:
        found = await missing(git_dir, shas, **kw)
        looked.set()
        return found

    monkeypatch.setattr(gitrepo, "missing_commits", seen)
    fd = _fetch_lock(mirror)
    c = _comment(1, sha, 7)
    try:
        task = asyncio.create_task(review_placement.place_comments(mirror.cfg, {7: [c]}))
        await looked.wait()
        await asyncio.sleep(0.1)
        assert not task.done() and mirror.fetches == []
        _git(Path(mirror.git_dir), "fetch", "-q", str(mirror.upstream), "refs/pull/7/head")
    finally:
        os.close(fd)
    await asyncio.wait_for(task, 30)
    assert mirror.fetches == [] and c.symbol == "svc.a::retry"


@pytest.mark.parametrize("busy", [False, True], ids=["lock-free", "lock-held"])
async def test_a_host_that_may_not_fetch_still_places_what_the_mirror_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, busy: bool
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    held, lost = _held_and_lost(mirror)
    mirror.cfg.github_token_unopened = True  # the host may not reach the remote
    fd = _fetch_lock(mirror) if busy else None
    try:
        await asyncio.wait_for(review_placement.place_comments(mirror.cfg, {7: [held, lost]}), 30)
    finally:
        if fd is not None:
            os.close(fd)
    assert mirror.fetches == []
    assert (held.symbol, lost.symbol) == ("svc.a::retry", "")


async def test_a_lock_file_that_cannot_be_opened_keeps_the_local_placement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    held, lost = _held_and_lost(mirror)
    os.mkdir(mirror_locks.fetch_lock_path(mirror.git_dir))
    await review_placement.place_comments(mirror.cfg, {7: [held, lost]})
    assert mirror.fetches == []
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

    async def definitions_held(
        self, org: str, ns: str, paths: list[str], *_: Any
    ) -> dict[str, tuple[set[str], set[str]]]:
        return {p: (set(), set()) for p in paths}


def _row(pr: int, path: str, symbol: str) -> dict[str, Any]:
    return {
        "pr_number": pr,
        "path": path,
        "symbol": symbol,
        "symbol_id": symbol,  # the fake index ids a definition by its name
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
        [_row(3, "deleted.py", ""), _row(2, "deleted.py", "f"), _row(1, "never.py", "f")],
    )
    assert await _lines(index) == ["- never.py #1, @ana)"]


async def test_an_unread_index_drops_no_comment() -> None:
    index = _Index({"a.py": True}, [], [_row(2, "a.py", "a::deleted"), _row(1, "b.py", "")])
    index.broken = True
    assert await _lines(index) == ["- a.py #2, @ana)", "- b.py #1, @ana)"]


def _file_holds(monkeypatch: pytest.MonkeyPatch, *defs: tuple[str, int, int]) -> tuple[Any, ...]:
    """`at` for a ranged read of a file holding `defs`: (qualified name, start, end)."""
    rows = [
        {"qualified_name": q, "symbol_id": q, "start_line": a, "end_line": b, "ambiguous": False}
        for q, a, b in defs
    ]

    async def _definitions_at(*_: Any) -> list[dict[str, Any]]:
        return rows

    monkeypatch.setattr(review_placement, "_definitions_at", _definitions_at)
    return (None, "git", "head")


async def test_a_ranged_read_matches_the_definitions_of_the_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = _Index({"a.py": True}, [])
    at = _file_holds(monkeypatch, ("a::A", 1, 30), ("a::A::f", 10, 20))
    seen: list[Any] = []

    async def review_comments_on_prs(*_: Any, **kw: Any) -> list[dict[str, Any]]:
        seen.append(kw["within"])
        return []

    index.review_comments_on_prs = review_comments_on_prs  # type: ignore[attr-defined]
    await reviews_for(index, "o", "n", [1], ["a.py"], per_pr=3, lines=(12, 14), at=at)
    await reviews_for(index, "o", "n", [1], ["a.py"], per_pr=3)
    await reviews_for(index, "o", "n", [1], ["a.py"], per_pr=3, lines=(12, 14))
    assert seen == [[("a.py", "a::A::f", ""), ("a.py", "a::A::f", "a::A::f")], None, []]


# ---- the reads on real SQL ------------------------------------------------------


def _reviews_table(*rows: str) -> CodeRepo:
    if clickhouse_local.CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    tables = ("code_pr_reviews", "code_files", "code_symbols", "code_pr_history")
    return CodeRepo(
        clickhouse_local.LocalCH(
            *(clickhouse_local.ddl(t) for t in (*tables, "code_index_state")),
            clickhouse_local.ddl_less_vector_codec("code_chunks"),
            *rows,
        )
    )


def _stored(cid: int, path: str, symbol: str, symbol_id: str | None = None) -> str:
    sid = symbol if symbol_id is None else symbol_id
    return (
        "INSERT INTO loom.code_pr_reviews (org, namespace, pr_number, comment_id, path, line, "
        "symbol, symbol_id, author, body, comment_created_at) "
        f"VALUES ('o', 'n', {cid}, {cid}, '{path}', 40, '{symbol}', '{sid}', 'ana', '{BODY}', toDateTime('2020-01-01 00:00:00') + {cid})"
    )


def _file(path: str, deleted: bool = False, error: str = "") -> str:
    gone = "now()" if deleted else "NULL"
    return (
        "INSERT INTO loom.code_files (org, namespace, path, tombstoned_at, index_error) "
        f"VALUES ('o', 'n', '{path}', {gone}, '{error}')"
    )


def _chunk(path: str, text: str) -> str:
    return (
        "INSERT INTO loom.code_chunks (org, namespace, embedding_model, path, chunk_id, content) "
        f"VALUES ('o', 'n', '{served_model_label(settings.embedding_model)}', '{path}', "
        f"generateUUIDv4(), {_quoted(text)})"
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
        _chunk("a.py", "def kept(): ..."),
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


async def test_the_pack_reads_further_pages_past_many_deleted_definitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(packs, "_REVIEW_ROWS", 5)  # twelve newer names fill two pages
    repo = _reviews_table(
        _file("a.py"),
        _chunk("a.py", "def kept(): ..."),
        _symbol("a.py", "a::kept", 1, 9),
        _stored(1, "a.py", "a::kept"),
        *(_stored(100 + i, "a.py", f"a::deleted{i}") for i in range(12)),
    )
    rows = await packs._reviews_for(repo, "o", "n", ["a.py"], exclude_pr=0)
    assert [line.split(" — ")[0] for line in packs.render_review_lines(rows)] == ["- a.py:a::kept"]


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


async def test_a_ranged_read_counts_the_file_and_shows_the_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = _file_holds(monkeypatch, ("a::f", 1, 9), ("a::g", 20, 30))
    repo = _reviews_table(
        _symbol("a.py", "a::f", 1, 9),
        _symbol("a.py", "a::g", 20, 30),
        _stored(1, "a.py", "a::f"),
        _stored(2, "a.py", "a::g"),
        _stored(3, "a.py", ""),
    )
    got = await reviews_for(repo, "o", "n", [1, 2, 3], ["a.py"], per_pr=3, lines=(22, 24), at=at)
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


async def test_a_deleted_overload_takes_its_comment_out_of_the_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    sha = mirror.pull(7, f"{_F_INT}\n{_F_DOUBLE}", _CPP)
    on_int, on_double = _comment(1, sha, 3), _comment(2, sha, 8)
    on_int.path = on_double.path = _CPP
    on_int.author, on_double.author = "on_int", "on_double"
    await review_placement.place_comments(mirror.cfg, {7: [on_int, on_double]})
    repo = _reviews_table(
        *await _written((_CPP, _F_INT)),
        *(_inserted(row) for row in review_rows("o", "n", 7, [on_int, on_double])),
    )
    pack = await packs._reviews_for(repo, "o", "n", [_CPP], exclude_pr=0)
    # the file still says f, so the other comment stays on the file, under no name
    assert _names(pack) == [("on_double", ""), ("on_int", "f")]
    head = _at_head(mirror, _F_INT, _CPP)
    ranged = await reviews_for(repo, "o", "n", [7], [_CPP], per_pr=3, lines=(1, 4), at=head)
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
        *await _written((_CPP, head)),
        *(_inserted(row) for row in review_rows("o", "n", 7, comments)),
    )
    pack = await packs._reviews_for(repo, "o", "n", [_CPP], exclude_pr=0)
    assert [r["author"] for r in pack] == shown


def _names(rows: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """(author, definition) of each comment of a pack's rows."""
    return sorted((r["author"], r["symbol"].rsplit("::", 1)[-1]) for r in rows)


async def _placed(
    mirror: _Mirror, pull: int, source: str, path: str, line: int, author: str
) -> ReviewComment:
    """A comment on `line` of `source`, the head of pull `pull`, placed."""
    c = _comment(pull, mirror.pull(pull, source, path), line)
    c.path, c.author = path, author
    await review_placement.place_comments(mirror.cfg, {pull: [c]})
    return c


def _at_head(mirror: _Mirror, source: str, path: str) -> tuple[Any, str, str]:
    """`at` for a ranged read at an indexed head holding `source`."""
    return mirror.cfg, mirror.git_dir, _merged_head(mirror, 99, source, path)


async def _shown(
    repo: CodeRepo, at: tuple[Any, str, str], path: str, lines: tuple[int, int]
) -> tuple[list[str], int]:
    """(the reviewers shown, the count on the file) of pull 7 for a ranged read at `at`."""
    got = await reviews_for(repo, "o", "n", [7], [path], per_pr=3, lines=lines, at=at)
    assert got is not None
    shown, count = got[7]
    return [r["reviewer"] for r in shown], count


async def test_a_full_range_of_a_long_path_keeps_its_reviews_and_file_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if clickhouse_local.CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    mirror = _Mirror(tmp_path, monkeypatch)
    path = "svc/" + "a" * 120 + ".py"
    source = "".join(f"def calculate_{i:03d}(): return 0\n" for i in range(400))
    at = _at_head(mirror, source, path)
    lines = (1, 400)
    keys = await review_placement.definitions_in_range_at(*at, [path], lines)
    assert len(keys) == 800
    _, unsplit = bind_query(
        "SELECT {within:Array(String)}", {"within": ["\n".join(key) for key in keys]}, UTC
    )
    assert len(unsplit["param_within"].encode()) > 128 * 1024

    name, sid = next(
        (name, sid) for _, name, sid in keys if sid and name.endswith("::calculate_399")
    )
    on_id, on_name, file_only = (_comment(cid, at[2], 400) for cid in (3, 2, 1))
    on_id.symbol, on_id.symbol_id, on_id.symbol_overloaded = name, sid, True
    on_id.author = "on_id"
    on_name.symbol, on_name.symbol_id, on_name.author = name, "old-signature", "on_name"
    for comment in (on_id, on_name, file_only):
        comment.path = path
    stored = review_rows("o", "n", 7, [on_id, on_name, file_only])
    ch = clickhouse_local.FieldBoundCH(
        tmp_path / "reviews", clickhouse_local.ddl("code_pr_reviews"), *map(_inserted, stored)
    )
    got = await reviews_for(CodeRepo(ch), "o", "n", [7], [path], per_pr=3, lines=lines, at=at)

    assert ch.statements == 1
    assert got is not None
    shown, count = got[7]
    assert [r["reviewer"] for r in shown] == ["on_id", "on_name"]
    assert count == 3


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
        *await _written((_CPP, head)), *map(_inserted, review_rows("o", "n", 7, [c]))
    )
    at = _at_head(mirror, head, _CPP)
    assert await _shown(repo, at, _CPP, on_int_lines) == (["on_int"], 1)
    assert await _shown(repo, at, _CPP, on_double_lines) == ([], 1)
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
        *await _written((path, two)), *map(_inserted, review_rows("o", "n", 7, [c]))
    )
    at = _at_head(mirror, two, path)
    assert await _shown(repo, at, path, (2, 4)) == (["on_int"], 1)
    assert await _shown(repo, at, path, (6, 8)) == ([], 1)


async def test_a_new_signature_beside_a_new_overload_leaves_the_comment_on_neither(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    c = await _placed(mirror, 7, _F_INT, _CPP, 3, "on_int")
    head = f"{_F_INT.replace('int a', 'long a')}\n{_F_DOUBLE}"
    repo = _reviews_table(
        *await _written((_CPP, head)), *map(_inserted, review_rows("o", "n", 7, [c]))
    )
    at = _at_head(mirror, head, _CPP)
    assert await _shown(repo, at, _CPP, (1, 4)) == ([], 1)
    assert await _shown(repo, at, _CPP, (6, 9)) == ([], 1)
    pack = await packs._reviews_for(repo, "o", "n", [_CPP], exclude_pr=0)
    assert _names(pack) == [("on_int", "")]


async def test_the_pack_names_only_the_comment_made_on_the_signature_the_file_has(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    old = await _placed(mirror, 7, _F_INT, _CPP, 3, "old")
    changed = _F_INT.replace("int a", "long a")
    new = await _placed(mirror, 8, changed, _CPP, 3, "new")
    new.created_at = AT.replace(year=2021)
    repo = _reviews_table(
        *await _written((_CPP, changed)),
        *map(_inserted, review_rows("o", "n", 7, [old])),
        *map(_inserted, review_rows("o", "n", 8, [new])),
    )
    pack = await packs._reviews_for(repo, "o", "n", [_CPP], exclude_pr=0)
    assert _names(pack) == [("new", "f"), ("old", "")]
    at = _at_head(mirror, changed, _CPP)
    assert await _shown(repo, at, _CPP, (1, 4)) == (["old"], 1)


@pytest.mark.parametrize(
    ("head", "shown"),
    [(_F_INT, ["ana"]), (f"{_F_INT}\n{_F_DOUBLE}", [])],
    ids=["one-definition", "overloads"],
)
async def test_a_comment_stored_without_an_id_is_on_no_overload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, head: str, shown: list[str]
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    parsed = await parse_symbols("o", "n", _CPP, head.encode(), time.monotonic() + 30)
    assert parsed is not None
    name = parsed.symbols[0].qualified_name
    repo = _reviews_table(*await _written((_CPP, head)), _stored(7, _CPP, name, symbol_id=""))
    at = _at_head(mirror, head, _CPP)
    assert await _shown(repo, at, _CPP, (1, 4)) == (shown, 1)
    pack = await packs._reviews_for(repo, "o", "n", [_CPP], exclude_pr=0)
    assert _names(pack) == [("ana", "")]


async def test_a_body_less_overload_counts_as_another_signature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    declared = "struct S {\n    virtual int f(int a) = 0;\n"
    both = declared + "    int f(double a) { return 2; }\n};\n"
    mirror = _Mirror(tmp_path, monkeypatch)
    c = await _placed(mirror, 7, both, _CPP, 3, "on_double")
    repo = _reviews_table(
        *await _written((_CPP, declared + "};\n")),
        *map(_inserted, review_rows("o", "n", 7, [c])),
    )
    pack = await packs._reviews_for(repo, "o", "n", [_CPP], exclude_pr=0)
    assert _names(pack) == [("on_double", "")]
    at = _at_head(mirror, declared + "};\n", _CPP)
    assert await _shown(repo, at, _CPP, (2, 2)) == ([], 1)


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
        *await _written((path, source)), *map(_inserted, review_rows("o", "n", 7, [c]))
    )
    at = _at_head(mirror, source, path)
    assert await _shown(repo, at, path, (2, 2)) == (["on_f"], 1)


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
        *await _written((_CPP, source)), *map(_inserted, review_rows("o", "n", 7, [c]))
    )
    at = _at_head(mirror, source, _CPP)
    assert await _shown(repo, at, _CPP, (1, 1)) == (["on_f"], 1)
    at = (mirror.cfg, mirror.git_dir, c.original_commit_id)
    got = await reviews_for(repo, "o", "n", [7], [_CPP], per_pr=3, lines=(1, 1), at=at)
    assert got is not None
    assert [r["reviewer"] for r in got[7][0]] == ["on_f"]


# ---- one id twice in a file: nothing says which of the two a line is on ----------

_TWINS = "if flag:\n    def f():\n        return 1\nelse:\n    def f():\n        return 2\n"
# one id, as an id leaves defaults out, for two signatures that differ in their first characters
_LONG_TWINS = "".join(
    f"{branch}:\n    def f(x={x}, {', '.join(f'a{i}=0' for i in range(80))}):\n        return {x}\n"
    for branch, x in (("if flag", 1), ("else", 100000000))
)
_IFDEF = (
    "#ifdef A\nint f(int a)\n{\n    return 1;\n}\n#else\n"
    "int f(int a)\n{\n    return 2;\n}\n#endif\n"
)
_CONST = "struct S {\n    int get() { return 1; }\n    int get() const { return 2; }\n};\n"


async def _read(
    repo: CodeRepo, mirror: _Mirror, sha: str, path: str, line: int
) -> tuple[list[str], int]:
    """`_shown` for one line of the file at `sha`."""
    return await _shown(repo, (mirror.cfg, mirror.git_dir, sha), path, (line, line))


@pytest.mark.parametrize(
    ("path", "source", "lines"),
    [
        ("svc/a.py", _TWINS, (3, 6)),
        ("svc/a.py", _LONG_TWINS, (3, 6)),
        (_CPP, _IFDEF, (4, 9)),
        (_CPP, _CONST, (2, 3)),
    ],
    ids=["if-else", "if-else-long-signature", "ifdef", "const-overload"],
)
async def test_a_comment_on_one_of_two_definitions_with_one_id_is_on_the_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    source: str,
    lines: tuple[int, int],
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    sha = mirror.pull(7, source, path)
    comments = [_comment(i, sha, line) for i, line in enumerate(lines, 1)]
    for c in comments:
        c.path = path
    await review_placement.place_comments(mirror.cfg, {7: comments})
    assert [(c.symbol, c.symbol_id) for c in comments] == [("", ""), ("", "")]
    repo = _reviews_table(
        *await _written((path, source)), *map(_inserted, review_rows("o", "n", 7, comments))
    )
    for line in lines:
        assert await _read(repo, mirror, sha, path, line) == ([], 2)


async def test_in_a_class_defined_twice_only_a_method_of_one_branch_takes_a_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "svc/a.py"
    source = (
        "if flag:\n    class C:\n        def m(self):\n            return 1\n"
        "        def only(self):\n            return 0\n"
        "else:\n    class C:\n        def m(self):\n            return 2\n"
    )
    mirror = _Mirror(tmp_path, monkeypatch)
    sha = mirror.pull(7, source, path)
    on = {line: _comment(line, sha, line) for line in (2, 4, 6)}
    for line, c in on.items():
        c.author = f"line{line}"
    await review_placement.place_comments(mirror.cfg, {7: list(on.values())})
    assert [c.symbol.endswith("C::only") for c in on.values()] == [False, False, True]
    assert [on[2].symbol, on[4].symbol] == ["", ""]
    repo = _reviews_table(
        *await _written((path, source)), *map(_inserted, review_rows("o", "n", 7, on.values()))
    )
    assert await _read(repo, mirror, sha, path, 4) == ([], 3)
    assert await _read(repo, mirror, sha, path, 6) == (["line6"], 3)


async def test_a_twin_inside_a_function_does_not_move_a_comment_out_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = "def outer():\n" + "".join(f"    {x}\n" for x in _TWINS.splitlines())
    mirror = _Mirror(tmp_path, monkeypatch)
    c = await _placed(mirror, 7, source, "svc/a.py", 4, "ana")
    assert (c.symbol, c.symbol_id) == ("", "")


async def test_a_definition_that_gains_a_twin_takes_its_comment_to_neither(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    c = await _placed(mirror, 7, "def f():\n    return 1\n", "svc/a.py", 2, "ana")
    assert c.symbol
    head = _merged_head(mirror, 8, _TWINS)
    repo = _reviews_table(
        *await _head_of(_TWINS, "svc/a.py"), *map(_inserted, review_rows("o", "n", 7, [c]))
    )
    for line in (3, 6):
        assert await _read(repo, mirror, head, "svc/a.py", line) == ([], 1)
    # the pack names the definition and no line, so the comment stays under its name
    pack = await packs._reviews_for(repo, "o", "n", ["svc/a.py"], exclude_pr=0)
    assert [(r["author"], r["symbol"]) for r in pack] == [("ana", c.symbol)]


async def test_a_comment_made_on_a_twin_stays_on_the_file_once_the_other_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    c = await _placed(mirror, 7, _TWINS, "svc/a.py", 3, "ana")
    lone = "def f():\n    return 1\n"
    head = _merged_head(mirror, 8, lone)
    repo = _reviews_table(
        *await _head_of(lone, "svc/a.py"), *map(_inserted, review_rows("o", "n", 7, [c]))
    )
    assert await _read(repo, mirror, head, "svc/a.py", 2) == ([], 1)
    pack = await packs._reviews_for(repo, "o", "n", ["svc/a.py"], exclude_pr=0)
    assert [(r["author"], r["symbol"]) for r in pack] == [("ana", "")]


@pytest.mark.parametrize("line", [2, 3, 6])
async def test_a_file_the_mirror_cannot_give_takes_no_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: int
) -> None:
    """The index keeps one of two definitions with one id, so it cannot stand in."""
    mirror = _Mirror(tmp_path, monkeypatch)
    c = await _placed(mirror, 7, "def f():\n    return 1\n", "svc/a.py", 2, "ana")
    repo = _reviews_table(
        *await _head_of(_TWINS, "svc/a.py"), *map(_inserted, review_rows("o", "n", 7, [c]))
    )
    assert await _read(repo, mirror, "f" * 40, "svc/a.py", line) == ([], 1)


# ---- two files, one name and id: one symbol row stands for both ------------------

_HELPER = "static void helper()\n{\n    work();\n}\n"
_A, _B = "src/a.cpp", "src/b.cpp"


def _quoted(text: str) -> str:
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n") + "'"


async def _written(*steps: tuple[str, str | None]) -> list[str]:
    """The statements that index `steps` in order, each a path with the source it now has
    (None: the file is deleted). As ingest does, a definition a file no longer holds is
    tombstoned only where the symbol row is that file's, and the file's chunks are."""
    model = served_model_label(settings.embedding_model)
    owner: dict[tuple[str, str], str] = {}
    chunks: dict[str, int] = {}
    out: list[str] = []
    for path, source in steps:
        parsed = None
        if source is not None:
            parsed = await parse_symbols("o", "n", path, source.encode(), time.monotonic() + 30)
        symbols = parsed.symbols if parsed else ()
        keys = {(s.qualified_name, s.id) for s in symbols}
        for name, sid in [k for k, at in owner.items() if at == path and k not in keys]:
            del owner[name, sid]
            out.append(
                "INSERT INTO loom.code_symbols (org, namespace, path, symbol_id, "
                "qualified_name, tier, tombstoned_at) VALUES ('o', 'n', "
                f"'{path}', '{sid}', '{name}', 'treesitter', now())"
            )
        owner.update(dict.fromkeys(keys, path))
        out += [_file(path, deleted=source is None)]
        out += (await _head_of(source, path))[1:] if source is not None else []
        pieces: list[tuple[str, list[str], str, str]] = [
            ("other", [], "now()", "") for _ in range(chunks.get(path, 0))
        ]
        if source is not None:
            pf = parse_with_outcome(path, source.encode())[0]
            pieces = [(c.kind, c.symbol_ids, "NULL", c.content) for c in chunk_file(pf)]
            pieces += [("other", [], "now()", "")] * max(0, chunks.get(path, 0) - len(pieces))
        chunks[path] = len(pieces)
        out += [
            "INSERT INTO loom.code_chunks (org, namespace, embedding_model, path, chunk_id, "
            f"kind, symbol_ids, tombstoned_at, content) VALUES ('o', 'n', '{model}', '{path}', "
            f"'{uuid.uuid5(uuid.NAMESPACE_URL, f'{path}:{i}')}', '{kind}', {ids!r}, {gone}, "
            f"{_quoted(text)})"
            for i, (kind, ids, gone, text) in enumerate(pieces)
        ]
    return out


_MERGED = [f"OPTIMIZE TABLE loom.{t} FINAL" for t in ("code_symbols", "code_chunks", "code_files")]


async def _pack_after(
    mirror: _Mirror,
    on: list[tuple[str, str, int]],
    steps: list[tuple[str, str | None]],
    merged: bool,
) -> list[tuple[str, str]]:
    """(author, definition) of each comment the pack keeps once `steps` are indexed, the
    comments made on `on`: (path, source, line), the later one newer."""
    stored: list[str] = []
    for n, (path, source, line) in enumerate(on, 7):
        c = await _placed(mirror, n, source, path, line, f"c{n - 7}")
        c.created_at = AT.replace(year=2020 + n - 7)
        assert c.symbol
        stored += map(_inserted, review_rows("o", "n", n, [c]))
    repo = _reviews_table(*await _written(*steps), *stored, *(_MERGED if merged else []))
    paths = list(dict.fromkeys(path for path, _, _ in on))
    rows = await packs._reviews_for(repo, "o", "n", paths, exclude_pr=0)
    return _names(rows)


_KEPT_A, _KEPT_B = ("c0", "helper"), ("c1", "helper")
_OTHER_X, _OTHER_Y = "int x()\n{\n    return 1;\n}\n", "int y()\n{\n    return 2;\n}\n"
_BOTH = [(_A, _HELPER), (_B, _HELPER)]


@pytest.mark.parametrize("merged", [False, True], ids=["unmerged", "merged"])
@pytest.mark.parametrize(
    ("steps", "kept"),
    [
        (_BOTH, [_KEPT_A, _KEPT_B]),
        (_BOTH[::-1], [_KEPT_A, _KEPT_B]),
        ([*_BOTH, (_A, _OTHER_X)], [_KEPT_B]),
        ([*_BOTH[::-1], (_A, _OTHER_X)], [_KEPT_B]),
        ([*_BOTH[::-1], (_A, None)], [_KEPT_B]),
        ([*_BOTH, (_A, _OTHER_X), (_B, _OTHER_Y)], []),
    ],
    ids=[
        "b-written-last",
        "a-written-last",
        "gone-from-a-row-of-b",
        "gone-from-a-row-of-a",
        "a-deleted",
        "gone-from-both",
    ],
)
async def test_the_pack_asks_the_file_for_a_definition_two_files_hold_alike(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    steps: list[tuple[str, str | None]],
    kept: list[tuple[str, str]],
    merged: bool,
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    on = [(_A, _HELPER, 3), (_B, _HELPER, 3)]
    assert await _pack_after(mirror, on, steps, merged) == kept


_H, _VIRTUAL = "src/A.h", "struct A {\n    virtual void f() = 0;\n};\n"
_BODY = "void A::f()\n{\n}\n"


@pytest.mark.parametrize(
    ("steps", "kept"),
    [
        ([(_H, _VIRTUAL), (_CPP, _BODY)], ["c0", "c1"]),
        ([(_CPP, _BODY), (_H, _VIRTUAL)], ["c0", "c1"]),
        ([(_CPP, _BODY), (_H, _VIRTUAL), (_H, "struct A {\n};\n")], ["c1"]),
    ],
    ids=["body-written-last", "header-written-last", "declaration-removed"],
)
@pytest.mark.parametrize("merged", [False, True], ids=["unmerged", "merged"])
async def test_the_pack_keeps_the_comments_of_a_declaration_and_of_its_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    steps: list[tuple[str, str | None]],
    kept: list[str],
    merged: bool,
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    on = [(_H, _VIRTUAL, 2), (_CPP, _BODY, 2)]
    assert await _pack_after(mirror, on, steps, merged) == [(author, "f") for author in kept]


async def test_a_definition_whose_row_went_elsewhere_keeps_its_comment_off_an_overload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    # f(int) written while it was alone, f(double) added later, f(int) copied to b
    on = [(_A, _F_INT, 3), (_A, f"{_F_INT}\n{_F_DOUBLE}", 8)]
    steps = [(_A, f"{_F_INT}\n{_F_DOUBLE}"), (_B, _F_INT)]
    assert await _pack_after(mirror, on, steps, False) == [("c0", "f"), ("c1", "f")]
    # and an unread file is matched to no comment
    c = await _placed(mirror, 9, _F_INT, _A, 3, "on_int")
    repo = _reviews_table(*await _written(*steps), *map(_inserted, review_rows("o", "n", 9, [c])))
    got = await reviews_for(
        repo,
        "o",
        "n",
        [9],
        [_A],
        per_pr=3,
        lines=(8, 8),
        at=(mirror.cfg, mirror.git_dir, "f" * 40),
    )
    assert got == {9: ([], 1)}


@pytest.mark.parametrize("order", [(_A, _B), (_B, _A)], ids=["a-then-b", "b-then-a"])
async def test_a_range_of_a_file_takes_no_comment_of_a_like_definition_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: tuple[str, str]
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    on = {
        _A: await _placed(mirror, 7, _HELPER, _A, 3, "on_a"),
        _B: await _placed(mirror, 8, _HELPER, _B, 3, "on_b"),
    }
    repo = _reviews_table(
        *await _written(*((path, _HELPER) for path in order)),
        *map(_inserted, review_rows("o", "n", 7, [on[_A]])),
        *map(_inserted, review_rows("o", "n", 8, [on[_B]])),
    )
    for pull, path in ((7, _A), (8, _B)):
        # read from the file, and with the file unread matched to nothing
        for sha, hit in ((on[path].original_commit_id, True), ("f" * 40, False)):
            got = await reviews_for(
                repo,
                "o",
                "n",
                [7, 8],
                [path],
                per_pr=3,
                lines=(3, 3),
                at=(mirror.cfg, mirror.git_dir, sha),
            )
            assert got is not None
            taken = {n: len(shown) for n, (shown, _) in got.items() if shown}
            assert taken == ({pull: 1} if hit else {})


_LONG = _F_INT.replace("int a", "long a")
_SAME_LINE = "static void x() {} static void helper() {}\n"
_ONE = "static void helper() {}\n"


@pytest.mark.parametrize("merged", [False, True], ids=["unmerged", "merged"])
@pytest.mark.parametrize(
    ("steps", "kept"),
    [
        ([(_A, f"{_LONG}\n{_F_DOUBLE}"), (_B, _LONG)], [("c0", "")]),
        ([(_B, _LONG), (_A, f"{_LONG}\n{_F_DOUBLE}")], [("c0", "")]),
        ([(_A, _LONG)], [("c0", "")]),
        # the row went to b, the chunks of a still tag the id
        ([(_A, _F_INT), (_B, _F_INT)], [("c0", "f")]),
        ([(_A, _OTHER_X)], []),
    ],
    ids=[
        "overload-row-elsewhere",
        "overload-row-here",
        "lone-signature-changed",
        "tagged-here",
        "name-gone",
    ],
)
async def test_the_pack_names_a_comment_only_by_the_id_its_file_still_has(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    steps: list[tuple[str, str | None]],
    kept: list[tuple[str, str]],
    merged: bool,
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    assert await _pack_after(mirror, [(_A, _F_INT, 3)], steps, merged) == kept


@pytest.mark.parametrize("merged", [False, True], ids=["unmerged", "merged"])
@pytest.mark.parametrize(
    ("made_on", "steps", "kept"),
    [
        # the second definition of a line has no tag: it is not known to be gone
        (_SAME_LINE, [(_A, _SAME_LINE), (_B, _ONE)], [("c0", "")]),
        (_SAME_LINE, [(_B, _ONE), (_A, _SAME_LINE)], [("c0", "helper")]),
        (_ONE, [(_A, _ONE), (_A, _OTHER_X)], []),
        # the text still says the name: not known
        (_ONE, [(_A, _ONE), (_A, "int x()\n{\n    return 1; /* helper */\n}\n")], [("c0", "")]),
        (
            _ONE,
            [(_A, _ONE), (_B, _ONE), (_A, "int x()\n{\n    return helper();\n}\n")],
            [("c0", "")],
        ),
        (_ONE, [(_A, _ONE), (_B, _ONE), (_A, "int helper_2()\n{\n    return 1;\n}\n")], []),
        # a file with no chunk gives no text to tell by
        (_ONE, [(_A, _ONE), (_A, "int x;\n")], [("c0", "")]),
    ],
    ids=[
        "untagged",
        "untagged-row-here",
        "deleted",
        "mentioned",
        "moved-and-called",
        "moved",
        "no-text",
    ],
)
async def test_the_pack_drops_a_comment_only_when_its_definition_is_known_gone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    made_on: str,
    steps: list[tuple[str, str | None]],
    kept: list[tuple[str, str]],
    merged: bool,
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    assert await _pack_after(mirror, [(_A, made_on, 1)], steps, merged) == kept


async def test_a_header_the_mirror_cannot_give_does_not_give_a_members_line_to_its_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    on_a = await _placed(mirror, 7, _VIRTUAL, _H, 1, "on_a")
    on_f = await _placed(mirror, 8, _VIRTUAL, _H, 2, "on_f")
    repo = _reviews_table(
        *await _written((_H, _VIRTUAL), (_CPP, _BODY)),
        *map(_inserted, review_rows("o", "n", 7, [on_a])),
        *map(_inserted, review_rows("o", "n", 8, [on_f])),
    )
    got = await reviews_for(
        repo,
        "o",
        "n",
        [7, 8],
        [_H],
        per_pr=3,
        lines=(2, 2),
        at=(mirror.cfg, mirror.git_dir, "f" * 40),
    )
    assert got is not None and [shown for shown, _ in got.values()] == [[], []]


_DOUBLE_AND_LONG = "int f(double a) { return 2; } int f(long a) { return 3; }\n"


@pytest.mark.parametrize("merged", [False, True], ids=["unmerged", "merged"])
@pytest.mark.parametrize("order", [(_A, _B), (_B, _A)], ids=["a-then-b", "b-then-a"])
async def test_a_deleted_overload_takes_no_name_beside_a_hidden_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: tuple[str, str], merged: bool
) -> None:
    source = {_A: _DOUBLE_AND_LONG, _B: _LONG}
    kept = await _pack_after(
        _Mirror(tmp_path, monkeypatch),
        [(_A, _F_INT, 3)],
        [(p, source[p]) for p in order],
        merged,
    )
    assert kept == [("c0", "")]  # the file may still say f: on the file, under no name


@pytest.mark.parametrize("merged", [False, True], ids=["unmerged", "merged"])
@pytest.mark.parametrize(
    ("steps", "name"),
    [
        ([(_A, _SAME_LINE), (_B, _ONE), (_B, None)], ""),
        ([(_B, _ONE), (_A, _SAME_LINE), (_B, None)], "helper"),
    ],
    ids=["copy-took-the-row", "file-kept-the-row"],
)
async def test_deleting_a_copy_elsewhere_keeps_the_comment_of_a_living_definition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    steps: list[tuple[str, str | None]],
    name: str,
    merged: bool,
) -> None:
    kept = await _pack_after(_Mirror(tmp_path, monkeypatch), [(_A, _SAME_LINE, 1)], steps, merged)
    assert kept == [("c0", name)]


@pytest.mark.parametrize(
    ("after", "kept"),
    [
        ("def other():\n    return 1\n", []),
        ("def other():\n    return helper()\n", [("c0", "")]),
        ("def other():\n    return 1  # was helper\n", [("c0", "")]),
        ('__all__ = ["other", "helper", "a_name_long_enough_for_a_chunk"]\n', [("c0", "")]),
        ("class B:\n    def helper(self):\n        return 2\n", [("c0", "")]),
    ],
    ids=["name-gone", "only-called", "only-in-a-comment", "only-in-all", "another-of-the-name"],
)
async def test_a_deleted_function_leaves_the_pack_once_its_file_no_longer_says_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: str, kept: list[tuple[str, str]]
) -> None:
    before = "def helper():\n    return 1\n"
    mirror = _Mirror(tmp_path, monkeypatch)
    on = [("svc/a.py", before, 2)]
    assert await _pack_after(mirror, on, [("svc/a.py", after)], False) == kept


_NOTEBOOK = (
    '{"cells":[{"cell_type":"code","source":[\n'
    "\n"
    '"def f(): return 1\\n",\n'
    '"def g(): return 2\\n"\n'
    "]}]}\n"
)


async def test_a_comment_in_a_notebook_is_on_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    c = await _placed(mirror, 7, _NOTEBOOK, "nb/a.ipynb", 3, "ana")
    assert (c.symbol, c.symbol_id) == ("", "")
    repo = _reviews_table(*map(_inserted, review_rows("o", "n", 7, [c])))
    for line in (2, 3, 4):
        assert await _read(repo, mirror, c.original_commit_id, "nb/a.ipynb", line) == ([], 1)


_TS_ONE = "class C {\n  read() { return 1; }\n}\n"
_TS_TWINS = "class C {\n  read() { return 1; }\n  static read() { return 3; }\n}\n"
_TS_SWAPPED = "class C {\n  static read() { return 3; }\n  read() { return 1; }\n}\n"
_TS_LITERAL_TWINS = _TS_TWINS.replace("read", '"read#2"')
_TS_LITERAL_SWAPPED = _TS_SWAPPED.replace("read", '"read#2"')
_NG_A = "namespace N {\n@Component({ selector: 'x' })\nexport class C { a() { return 1; } }\n}\n"
_NG_B = _NG_A.replace("a()", "b()")
_TS_SPACED = "class C {\n  read() { return 1; }\n  static read( ) { return 3; }\n}\n"
_TS_SPACED_SWAPPED = "class C {\n  static read( ) { return 3; }\n  read() { return 1; }\n}\n"
_SWIFT = "extension C {\n  func read() {}\n}\nextension C {\n  func read() {}\n}\n"
# past the length a signature is cut to
_SWIFT_LONG = _SWIFT.replace("read()", "read(" + ", ".join(f"a{i}: Int" for i in range(60)) + ")")


@pytest.mark.parametrize(
    ("path", "made_on", "head", "lines"),
    [
        ("w/items.ts", _TS_TWINS, _TS_SWAPPED, (2, 3)),
        ("w/items.ts", _TS_LITERAL_TWINS, _TS_LITERAL_SWAPPED, (2, 3)),
        # the selector is part of the first class's id, written after the numbering
        ("w/items.ts", _NG_A + _NG_B, _NG_B + _NG_A, (2, 6)),
        ("w/items.ts", _TS_ONE, _TS_SWAPPED, (2, 3)),
        ("w/items.ts", _TS_SPACED, _TS_SPACED_SWAPPED, (2, 3)),
        ("w/C.swift", _SWIFT, _SWIFT, (2, 5)),
        ("w/C.swift", _SWIFT_LONG, _SWIFT_LONG, (2, 5)),
    ],
    ids=[
        "typescript-swapped",
        "typescript-literal-name-swapped",
        "angular-components-swapped",
        "typescript-gains-a-twin",
        "typescript-spaced",
        "swift",
        "swift-long-signature",
    ],
)
async def test_a_numbered_twin_takes_no_comment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    made_on: str,
    head: str,
    lines: tuple[int, int],
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    # `_placed` numbers a comment by its pull, and a stored comment is one row for its number
    made = [await _placed(mirror, 5 + n, made_on, path, n, f"r{n}") for n in lines]
    repo = _reviews_table(*map(_inserted, review_rows("o", "n", 7, made)))
    at = _at_head(mirror, head, path)
    for line in lines:
        assert await _shown(repo, at, path, (line, line)) == ([], 2)


@pytest.mark.parametrize(
    ("methods", "shown"),
    [
        (['"read#2"()'], ["r2"]),
        (["read()", '"read#2"()'], ["r2", "r3"]),
        (['"read#2"()', "read()"], ["r2", "r3"]),
        (['"case #1"()', '"case #2"()'], ["r2", "r3"]),
        # the parser numbers the second `read` past the literal name: `read#3`
        (["read()", "static read()", '"read#2"()'], [None, None, "r4"]),
    ],
    ids=["alone", "after-its-base", "before-its-base", "two-literals", "beside-twins"],
)
async def test_a_name_that_only_looks_numbered_keeps_its_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, methods: list[str], shown: list[str | None]
) -> None:
    source = "class C {\n" + "".join(f"  {m} {{ return 1; }}\n" for m in methods) + "}\n"
    mirror = _Mirror(tmp_path, monkeypatch)
    lines = range(2, 2 + len(methods))
    made = [await _placed(mirror, 5 + n, source, "w/items.ts", n, f"r{n}") for n in lines]
    repo = _reviews_table(*map(_inserted, review_rows("o", "n", 7, made)))
    at = _at_head(mirror, source, "w/items.ts")
    for line, reviewer in zip(lines, shown, strict=True):
        got, count = await _shown(repo, at, "w/items.ts", (line, line))
        assert (got, count) == ([reviewer] if reviewer else [], len(methods))


_TS_LITERAL_BESIDE = _TS_TWINS.replace("}\n}\n", '}\n  "read#2"() { return 4; }\n}\n')
_TS_LITERAL_ALONE = 'class C {\n  "read#2"() { return 4; }\n}\n'
_TS_NUMBER = 'class C {\n  "#2"() { return 1; }\n}\n'
_TS_CASES = 'class C {\n  "case #1"() { return 1; }\n  case() { return 2; }\n}\n'
# two called `case `: the parser numbers the second `case #2`
_TS_CASE_TWINS = 'class C {\n  "case "() { return 1; }\n  static "case "() { return 3; }\n}\n'
_TS_CASE_BESIDE = 'class C {\n  "case "() { return 1; }\n  "case #2"() { return 2; }\n}\n'


@pytest.mark.parametrize("merged", [False, True], ids=["unmerged", "merged"])
@pytest.mark.parametrize(
    ("made_on", "line", "head", "kept"),
    [
        # once the method is gone the second `read` is numbered into its id
        (_TS_LITERAL_BESIDE, 4, _TS_TWINS, [("c0", "")]),
        # alive, its name cannot be told from the parser's number, beside a `read` or not
        (_TS_LITERAL_BESIDE, 4, _TS_LITERAL_BESIDE, [("c0", "")]),
        (_TS_LITERAL_ALONE, 2, _TS_LITERAL_ALONE, [("c0", "")]),
        (_TS_CASES, 2, _TS_CASES, [("c0", "")]),
        (_TS_CASE_BESIDE, 3, _TS_CASE_TWINS, [("c0", "")]),
        # a `2` left in the file does not hold a name whose `read` is gone
        (_TS_LITERAL_ALONE, 2, "class C {\n  other() { return 2; }\n}\n", []),
        # a name that is only a number asks the file for the number, not for its class
        (_TS_NUMBER, 2, _TS_NUMBER.replace("C", "D"), [("c0", "")]),
    ],
    ids=[
        "deleted-beside-twins",
        "alive-beside-twins",
        "alone",
        "number-after-a-space",
        "numbered-into-a-literal-beside-blank-twins",
        "only-a-digit",
        "only-a-number",
    ],
)
async def test_the_pack_does_not_name_a_definition_by_what_may_be_a_number(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    made_on: str,
    line: int,
    head: str,
    kept: list[tuple[str, str]],
    merged: bool,
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    on = [("w/items.ts", made_on, line)]
    assert await _pack_after(mirror, on, [("w/items.ts", head)], merged) == kept


@pytest.mark.parametrize("merged", [False, True], ids=["unmerged", "merged"])
@pytest.mark.parametrize(
    "second",
    [_TS_TWINS, "class C {\n  read() { return 1; }\n}\n"],
    ids=["twins-in-both", "a-read-in-the-second"],
)
async def test_the_pack_does_not_name_a_number_whose_plain_row_another_file_took(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second: str, merged: bool
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    on = [("w/items.ts", _TS_LITERAL_BESIDE, 4)]
    steps: list[tuple[str, str | None]] = [("w/items.ts", _TS_TWINS), ("w/items.tsx", second)]
    assert await _pack_after(mirror, on, steps, merged) == [("c0", "")]


async def test_a_numbered_name_only_a_chunk_tags_names_its_path_beside_the_plain_one() -> None:
    index = _Index({"a.ts": True}, [("a.ts", "a::C::read", 2, 2)])

    async def held(*_: Any) -> dict[str, tuple[set[str], set[str]]]:
        return {"a.ts": ({"a::C::read#2"}, {"read", "2"})}

    index.definitions_held = held
    comments = [_row(3, "a.ts", "a::C::read#2")]
    kept, read = await review_placement.at_head(index, "o", "n", comments)
    assert ([c["symbol"] for c in kept], read) == ([""], True)


def test_a_named_comment_keeps_the_place_of_its_files_newest_one() -> None:
    others = [_row(8 - i, f"{name}.py", "") for i, name in enumerate("bcdef")]
    rows = [_row(9, "a.py", ""), *others, _row(1, "a.py", "a::kept")]
    assert [line.split(" — ")[0] for line in packs.render_review_lines(rows)] == [
        "- a.py:a::kept",
        "- b.py",
        "- c.py",
        "- d.py",
        "- e.py",
    ]


async def test_a_deleted_file_with_only_comments_on_the_file_drops() -> None:
    assert await _lines(_Index({"a.py": False}, [], [_row(3, "a.py", "")])) == []


def test_a_named_comment_takes_its_files_line_before_a_newer_unnamed_one() -> None:
    rows = [
        _row(3, "a.py", ""),
        _row(2, "a.py", "a::kept"),
        _row(1, "b.py", ""),
    ]
    lines = packs.render_review_lines(rows)
    assert [x.split(" — ")[0] for x in lines] == ["- a.py:a::kept", "- b.py"]


async def test_a_later_page_that_fails_keeps_the_pages_already_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(packs, "_REVIEW_ROWS", 2)
    index = _Index({"a.py": True}, [("a.py", "a::f", 1, 9), ("a.py", "a::g", 10, 19)])

    async def review_comments_for(*_: Any, offset: int = 0, **__: Any) -> list[dict[str, Any]]:
        if offset:
            raise RuntimeError("the second page is not read")
        return [_row(2, "a.py", "a::f"), _row(1, "a.py", "a::g")]

    index.review_comments_for = review_comments_for  # type: ignore[method-assign]
    rows = await packs._reviews_for(index, "o", "n", ["a.py", "b.py"], exclude_pr=0)
    assert [r["symbol"] for r in rows] == ["a::f", "a::g"]


@pytest.mark.parametrize(
    ("page", "gone"), [(1, 0), (1000, 999)], ids=["one-row-pages", "default-pages"]
)
async def test_the_pack_reads_on_while_a_shown_path_names_no_definition(
    monkeypatch: pytest.MonkeyPatch, page: int, gone: int
) -> None:
    """The newest comment is on the file, so the path has its line after one page; the
    comment that names a definition of it is a page further."""
    monkeypatch.setattr(packs, "_REVIEW_ROWS", page)
    deleted = (
        "INSERT INTO loom.code_pr_reviews (org, namespace, pr_number, comment_id, path, line, "
        "symbol, symbol_id, author, body, comment_created_at) SELECT 'o', 'n', 10 + number, "
        "10 + number, 'a.py', 40, concat('a::gone', toString(number)), "
        "concat('a::gone', toString(number)), 'ana', "
        f"'{BODY}', toDateTime('2020-01-01 00:00:00') + 10 + number FROM numbers({gone})"
    )
    repo = _reviews_table(
        _file("a.py"),
        _chunk("a.py", "def kept(): ..."),
        _symbol("a.py", "a::kept", 1, 9),
        _stored(1, "a.py", "a::kept"),
        *([deleted] if gone else []),
        _stored(5000, "a.py", ""),
    )
    rows = await packs._reviews_for(repo, "o", "n", ["a.py"], exclude_pr=0)
    assert [line.split(" — ")[0] for line in packs.render_review_lines(rows)] == ["- a.py:a::kept"]


def _paged(index: _Index, *pages: list[dict[str, Any]]) -> list[int]:
    """`index` answering its review comments from `pages`, the last one again past them;
    the offsets asked for."""
    asked: list[int] = []

    async def review_comments_for(*_: Any, offset: int = 0, limit: int = 0, **__: Any) -> Any:
        asked.append(offset // limit)
        return list(pages[min(offset // limit, len(pages) - 1)])[:limit]

    index.review_comments_for = review_comments_for  # type: ignore[method-assign]
    return asked


@pytest.mark.parametrize(
    ("lengths", "asked"),
    [
        ([2, 2, 2, 2, 2, 2], [0, 1, 2, 3, 4]),
        ([2, 1], [0, 1]),
        ([2, 0], [0, 1]),
    ],
    ids=["five-pages-at-most", "a-short-page-ends", "an-empty-page-ends"],
)
async def test_a_path_with_no_named_comment_is_read_for_a_bounded_number_of_pages(
    monkeypatch: pytest.MonkeyPatch, lengths: list[int], asked: list[int]
) -> None:
    monkeypatch.setattr(packs, "_REVIEW_ROWS", 2)
    index = _Index({"a.py": True}, [])
    # the comment on the file, then one definition a row, each since removed
    gone = (_row(99 - i, "a.py", f"a::gone{i}") for i in range(sum(lengths) - 1))
    rows = iter([_row(100, "a.py", ""), *gone])
    got = _paged(index, *([next(rows) for _ in range(n)] for n in lengths))
    assert await _lines(index) == ["- a.py #100, @ana)"]
    assert got == asked


async def test_the_reading_ends_once_each_shown_path_names_a_definition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = [f"p{i}.py" for i in range(6)]
    monkeypatch.setattr(packs, "_REVIEW_ROWS", 6)
    index = _Index({p: True for p in paths}, [(p, "f", 1, 9) for p in paths])
    first = [_row(9 - i, p, "f") for i, p in enumerate(paths[:5])] + [_row(1, "p5.py", "")]
    asked = _paged(index, first)
    rows = await packs._reviews_for(index, "o", "n", paths, exclude_pr=0)
    assert len(packs.render_review_lines(rows)) == 5 and asked == [0]


async def test_a_later_page_names_a_shown_path_and_leaves_the_order_of_the_five(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = [f"p{i}.py" for i in range(6)]
    monkeypatch.setattr(packs, "_REVIEW_ROWS", 6)
    defs = [(p, "f", 1, 9) for p in paths] + [(p, "g", 10, 19) for p in paths]
    index = _Index({p: True for p in paths}, defs)
    first = [_row(20, "p0.py", "")] + [_row(19 - i, p, "f") for i, p in enumerate(paths[1:])]
    later = [_row(3, "p5.py", "g"), _row(2, "p1.py", "g"), _row(1, "p0.py", "f")]
    asked = _paged(index, first, later)
    rows = await packs._reviews_for(index, "o", "n", paths, exclude_pr=0)
    assert [line.split(" — ")[0] for line in packs.render_review_lines(rows)] == [
        "- p0.py:f",
        "- p1.py:f",
        "- p2.py:f",
        "- p3.py:f",
        "- p4.py:f",
    ]
    assert asked == [0, 1]


async def test_a_path_not_read_yet_is_read_on_for_though_every_line_so_far_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(packs, "_REVIEW_ROWS", 2)
    defs = [("a.py", "f", 1, 9), ("a.py", "h", 10, 19), ("b.py", "g", 1, 9)]
    index = _Index({"a.py": True, "b.py": True}, defs)
    asked = _paged(index, [_row(3, "a.py", "f"), _row(2, "a.py", "h")], [_row(1, "b.py", "g")])
    rows = await packs._reviews_for(index, "o", "n", ["a.py", "b.py"], exclude_pr=0)
    assert [line.split(" — ")[0] for line in packs.render_review_lines(rows)] == [
        "- a.py:f",
        "- b.py:g",
    ]
    assert asked == [0, 1]


async def test_a_page_not_read_for_one_path_does_not_hide_the_next_paths_comment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The definitions of `a.py` are past the read's bound; those of `b.py` are not."""
    monkeypatch.setattr(packs, "_REVIEW_ROWS", 2)
    index = _Index({"a.py": True, "b.py": True}, [("b.py", "g", 1, 9)])
    rows_of = index.functions_for_paths

    async def functions_for_paths(org: str, ns: str, paths: list[str], **kw: Any) -> Any:
        if "a.py" in paths:
            raise RuntimeError("too many definitions")
        return await rows_of(org, ns, paths, **kw)

    index.functions_for_paths = functions_for_paths  # type: ignore[method-assign]
    asked = _paged(
        index, [_row(3, "a.py", "a::f"), _row(2, "a.py", "a::h")], [_row(1, "b.py", "g")]
    )
    rows = await packs._reviews_for(index, "o", "n", ["a.py", "b.py"], exclude_pr=0)
    assert [line.split(" — ")[0] for line in packs.render_review_lines(rows)] == [
        "- a.py",
        "- b.py:g",
    ]
    assert asked == [0, 1]


async def test_a_line_left_on_its_path_takes_a_name_from_a_page_read_for_another_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first page is not read; `b.py` still needs a line, and the page after it names
    a definition of `a.py`."""
    monkeypatch.setattr(packs, "_REVIEW_ROWS", 1)
    defs = [("a.py", "f", 1, 9), ("a.py", "h", 10, 19), ("b.py", "g", 1, 9)]
    index = _Index({"a.py": True, "b.py": True}, defs)
    rows_of = index.functions_for_paths
    reads: list[list[str]] = []

    async def functions_for_paths(org: str, ns: str, paths: list[str], **kw: Any) -> Any:
        reads.append(paths)
        if len(reads) == 1:
            raise RuntimeError("the first page is not read")
        return await rows_of(org, ns, paths, **kw)

    index.functions_for_paths = functions_for_paths  # type: ignore[method-assign]
    pages = [_row(3, "a.py", "f")], [_row(2, "b.py", "g")], [_row(1, "a.py", "h")]
    asked = _paged(index, *pages)
    rows = await packs._reviews_for(index, "o", "n", ["a.py", "b.py"], exclude_pr=0)
    assert [line.split(" — ")[0] for line in packs.render_review_lines(rows)] == [
        "- a.py:h",
        "- b.py:g",
    ]
    assert asked == [0, 1, 2]


async def test_a_page_not_read_ends_the_reading_once_every_path_has_its_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A further page could only change what the line says (its definition, excerpt, pull
    request and author), and none is read for that after a page the index could not be
    read for."""
    monkeypatch.setattr(packs, "_REVIEW_ROWS", 1)
    index = _Index({"a.py": True}, [])
    index.broken = True
    asked = _paged(index, [_row(2, "a.py", "a::f")], [_row(1, "a.py", "a::g")])
    assert await _lines(index) == ["- a.py #2, @ana)"]
    assert asked == [0]


class _Lagging(_Index):
    """A replica behind the ingest, which removed `a::removed`: a plain read of the one
    kind `late` names still finds it, and a sequential read never does."""

    def __init__(self, late: str) -> None:
        super().__init__({"a.py": True}, [], [_row(1, "a.py", "a::removed")])
        self.late = late
        self.sequential: dict[str, bool] = {}

    def _stale(self, kind: str) -> bool:
        self.sequential[kind] = sequential_reads_active()
        return self.late == kind and not sequential_reads_active()

    async def review_comments_for(
        self, org: str, ns: str, paths: list[str], **_: Any
    ) -> list[dict[str, Any]]:
        # the history sync writes the comments, not the pass that builds the pack
        self.comments_sequential = sequential_reads_active()
        return await super().review_comments_for(org, ns, paths)

    async def paths_indexed(self, org: str, ns: str, paths: list[str]) -> dict[str, bool]:
        # a lagging file row is live; once the delete is seen the file is gone
        stale = self._stale("file")
        return {"a.py": stale or self.late != "file"}

    async def functions_for_paths(
        self, org: str, ns: str, paths: list[str], **_: Any
    ) -> list[dict[str, Any]]:
        stale = self._stale("rows") or (self.late == "file" and not sequential_reads_active())
        row = {"path": "a.py", "qualified_name": "a::removed", "symbol_id": "a::removed"}
        return [row] if stale else []

    async def definitions_held(
        self, org: str, ns: str, paths: list[str], *_: Any
    ) -> dict[str, tuple[set[str], set[str]]]:
        stale = self._stale("chunks")
        return {"a.py": ({"a::removed"}, {"removed"}) if stale else (set(), set())}


@pytest.mark.parametrize("late", ["file", "rows", "chunks"])
async def test_the_pack_built_after_the_ingest_reads_with_sequential_consistency(
    late: str,
) -> None:
    for after_ingest, shown in ((True, []), (False, ["- a.py:a::removed"])):
        index = _Lagging(late)
        rows = await packs._reviews_for(
            index, "o", "n", ["a.py"], exclude_pr=0, after_ingest=after_ingest
        )
        assert [x.split(" — ")[0] for x in packs.render_review_lines(rows)] == shown
        assert index.sequential and set(index.sequential.values()) == {after_ingest}
        assert index.comments_sequential is False


@pytest.mark.parametrize("after_ingest", [True, False])
async def test_the_pack_builder_hands_the_review_section_the_consistency_asked_for(
    monkeypatch: pytest.MonkeyPatch, after_ingest: bool
) -> None:
    got: list[bool] = []

    async def reviews(*_: Any, **kw: Any) -> list[dict[str, Any]]:
        got.append(kw["after_ingest"])
        return []

    class _NoRows:
        async def query_all(self, *a: Any, **k: Any) -> list[Any]:
            return []

    monkeypatch.setattr(packs, "_reviews_for", reviews)
    await packs.build_pr_pack(
        CodeRepo(_NoRows()),  # type: ignore[arg-type]
        "o",
        "n",
        pr_number=7,
        title="t",
        commit_sha="c" * 40,
        changed_paths=["a.py"],
        changed_symbols=[],
        **({"after_ingest": True} if after_ingest else {}),
    )
    assert got == [after_ingest]


# a definition named from its line: dropping the one above it hands the next one that name
_GO_INITS = "package p\nfunc init() { registerA() }\nfunc init() { registerB() }\n"
_TS_CALLS = "test(firstName, () => a())\ntest(secondName, () => b())\n"
_TS_SUITE = "describe({name}, () => {{\n  function setup() {{\n    {body}()\n  }}\n}})\n"
_TS_NESTED = "test('outer', async t => {{\n{calls}}})\n"
_TS_INNER = "  await t.test({name}, () => {body}())\n"
_TS_MOCKS = "vi.mock(firstPath, () => a())\nvi.mock(secondPath, () => b())\n"
# a title with no letter or digit the name keeps, so the name is the line's
_TS_UNREAD = "test('测试', () => a())\ntest('試験', () => b())\n"


def _without_line(source: str, line: int) -> str:
    lines = source.splitlines(keepends=True)
    return "".join(lines[: line - 1] + lines[line:])


@pytest.mark.parametrize(
    ("path", "made_on", "line", "head", "head_line"),
    [
        ("w/a.go", _GO_INITS, 2, _without_line(_GO_INITS, 2), 2),
        ("w/a.test.ts", _TS_CALLS, 1, _without_line(_TS_CALLS, 1), 1),
        (
            "w/a.test.ts",
            _TS_SUITE.format(name="a", body="one") + _TS_SUITE.format(name="b", body="two"),
            3,
            _TS_SUITE.format(name="b", body="two"),
            3,
        ),
        (
            "w/a.test.ts",
            _TS_NESTED.format(
                calls=_TS_INNER.format(name="a", body="one")
                + _TS_INNER.format(name="b", body="two")
            ),
            2,
            _TS_NESTED.format(calls=_TS_INNER.format(name="b", body="two")),
            2,
        ),
        ("w/a.test.js", _TS_MOCKS, 1, _without_line(_TS_MOCKS, 1), 1),
        ("w/a.test.ts", _TS_UNREAD, 1, _without_line(_TS_UNREAD, 1), 1),
    ],
    ids=["go-init", "ts-test", "ts-in-a-suite", "ts-nested-test", "js-mock", "ts-unread-title"],
)
async def test_a_definition_named_from_its_line_takes_no_comment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    made_on: str,
    line: int,
    head: str,
    head_line: int,
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    c = await _placed(mirror, 7, made_on, path, line, "ana")
    repo = _reviews_table(
        *await _written((path, head)), *map(_inserted, review_rows("o", "n", 7, [c]))
    )
    at = _at_head(mirror, head, path)
    shown = await _shown(repo, at, path, (head_line, head_line))
    pack = await packs._reviews_for(repo, "o", "n", [path], exclude_pr=0)
    # the survivor inherits no review: stored on the file, not in its range, unnamed in a pack
    assert (c.symbol, c.symbol_id, shown, [(r["author"], r["symbol"]) for r in pack]) == (
        "",
        "",
        ([], 1),
        [("ana", "")],
    )


@pytest.mark.parametrize(
    ("path", "made_on", "line"),
    [("w/a.go", _GO_INITS, 2), ("w/a.test.ts", _TS_CALLS, 1)],
    ids=["go-init", "ts-test"],
)
async def test_a_range_takes_no_comment_through_an_id_made_from_a_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, made_on: str, line: int
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    c = await _placed(mirror, 7, made_on, path, line, "ana")
    rows = await review_placement._definitions_at(
        mirror.cfg, mirror.git_dir, c.original_commit_id, path
    )
    row = next(r for r in rows if r["start_line"] == line)
    # a row that names the definition anyway: the range still does not match through the id
    c.symbol, c.symbol_id = row["qualified_name"], row["symbol_id"]
    repo = _reviews_table(*map(_inserted, review_rows("o", "n", 7, [c])))
    at = _at_head(mirror, _without_line(made_on, line), path)
    assert await _shown(repo, at, path, (line, line)) == ([], 1)


@pytest.mark.parametrize(
    ("path", "source", "line", "name"),
    [
        ("w/a.ts", "function test_L1() {\n  return 1\n}\n", 2, "test_L1"),
        ("w/a.test.ts", "test('adds', () => {\n  one()\n})\n", 2, "test_adds"),
        ("w/a.go", "package p\ntype R struct{}\nfunc (r R) init() {\n}\n", 3, "init"),
        (
            "w/a.test.ts",
            "test(name, () => {\n  one()\n})\nfunction after() {\n  two()\n}\n",
            5,
            "after",
        ),
    ],
    ids=["written-as-test_L1", "titled-test", "go-init-method", "after-a-line-named-test"],
)
async def test_a_definition_the_source_names_keeps_its_comment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    source: str,
    line: int,
    name: str,
) -> None:
    mirror = _Mirror(tmp_path, monkeypatch)
    c = await _placed(mirror, 7, source, path, line, "ana")
    assert c.symbol.rsplit("::", 1)[-1] == name

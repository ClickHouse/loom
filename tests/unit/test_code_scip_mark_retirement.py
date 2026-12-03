"""A stale mark retires only on positive evidence that an apply of the file finished.

`retire_published_marks` used to read the absence of a `failed` batch row as proof that
nothing had failed, so a partial apply — symbols in, the edge insert raised, a later batch
moving the watermark past that file — and a namespace whose batch records aged out both
emptied the mark. Both read the same now: the file must hold a compiler-tier symbol row
stamped with the watermark's commit, and, when the store holds any compiler-tier edge row
of it, an edge row stamped with that same commit — an apply's own record that both of its
inserts wrote the file there — or every mark stays. Real SQL on clickhouse-local: the rows below are the tables' own definitions,
and a retirement's write is its payload (the store insert needs a server this suite has
not).
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import gitrepo
from server.code.app.index.scip_delta import retire_published_marks
from server.code.domain.index import repos
from server.code.store.index import CodeRepo
from tests.unit import clickhouse_local

ORG, NS = "o", "n"
C0 = "a" * 40
C1 = "b" * 40
C2 = "c" * 40
BATCH = "6f1e2b7c-0000-4000-8000-000000000001"
PATH = "src/a.cc"
DDL = (
    clickhouse_local.ddl("code_index_state"),
    clickhouse_local.ddl("code_symbols"),
    clickhouse_local.ddl("code_edges"),
    clickhouse_local.ddl("code_scip_batches"),
)


def _lit(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, int):
        return str(value)
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def _insert(table: str, rows: list[dict[str, Any]]) -> str:
    cols = list(rows[0])
    values = ", ".join("(" + ", ".join(_lit(r[c]) for c in cols) + ")" for r in rows)
    return f"INSERT INTO loom.{table} ({', '.join(cols)}) VALUES {values}"


def _mark(tier: str, commit: str, *, path: str = PATH, version: int = 1500) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": NS,
        "state_key": f"scip_stale:{tier}:{path}",
        "state_value": commit,
        "detail": "",
        "version": version,
    }


def _watermark(key: str, commit: str, *, detail: str = "", version: int = 2000) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": NS,
        "state_key": key,
        "state_value": commit,
        "detail": detail,
        "version": version,
    }


def _batch(status: str, *, commit: str = C1, version: int = 1200) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": NS,
        "batch_id": BATCH,
        "commit_sha": commit,
        "status": status,
        "producer": "clang",
        "version": version,
    }


def _symbol(*, stamped: str = "", path: str = PATH, version: int = 3000) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": NS,
        "tier": "scip",
        "qualified_name": f"f::{path}",
        "symbol_id": f"s::{path}",
        "path": path,
        "indexed_commit": stamped,
        "version": version,
    }


def _edge(*, stamped: str = "", path: str = PATH, version: int = 3000) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": NS,
        "tier": "scip",
        "edge_kind": "calls",
        "to_symbol_id": "s::callee",
        "from_symbol_id": f"s::{path}",
        "path": path,
        "indexed_commit": stamped,
        "version": version,
    }


def _health(tier: str, state: str) -> dict[str, Any]:
    record = {
        "state": state,
        "kind": "dependency_unavailable" if state == "unavailable" else "",
        "error": "",
        "fix": "",
        "failing_since": "",
        "last_failed_at": "",
        "failed_passes": 0,
        "last_ok_at": "",
    }
    return {
        "org": ORG,
        "namespace": NS,
        "state_key": f"tier_health:{tier}",
        "state_value": json.dumps(record),
        "detail": "",
        "version": 2100,
    }


class _Local:
    """clickhouse-local for the reads; the state writes recorded, since the store's insert
    needs a server. What a retirement writes is its payload."""

    def __init__(self, *setup: str) -> None:
        self.local = clickhouse_local.LocalCH(*setup)
        self.writes: list[tuple[str, list[dict[str, Any]]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        return await self.local.query_all(sql, params, **kw)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        return await self.local.query_one(sql, params, **kw)

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.writes.append((table, rows))


def _ch(*rows: tuple[str, dict[str, Any]]) -> _Local:
    by_table: dict[str, list[dict[str, Any]]] = {}
    for table, row in rows:
        by_table.setdefault(table, []).append(row)
    return _Local(*DDL, *(_insert(table, rs) for table, rs in by_table.items()))


def _mirror(monkeypatch: pytest.MonkeyPatch, blobs: dict[tuple[str, str], bytes]) -> None:
    """A mirror holding `blobs` at `(commit, path)`, its commits all present."""

    async def has_commit(_git_dir: str, _commit: str) -> bool:
        return True

    async def blob_ids(_git_dir: str, pairs: list[tuple[str, str]]) -> list[bytes | None]:
        return [blobs.get((commit, path)) for commit, path in pairs]

    monkeypatch.setattr(gitrepo, "has_commit", has_commit)
    monkeypatch.setattr(gitrepo, "blob_ids", blob_ids)
    monkeypatch.setattr(
        repos, "repo_for_namespace", lambda org, ns: SimpleNamespace(git_dir="/mirror")
    )


def _retire(ch: _Local, tier: str = "clang", watermark: str = "scip_commit") -> set[str]:
    return asyncio.run(retire_published_marks(CodeRepo(ch), ORG, NS, tier, watermark))


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_partial_apply_that_published_symbols_keeps_the_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The apply wrote the file's symbols stamped `C1`, its edge insert raised, and a later
    # batch moved the watermark to `C2`: no row of the file carries `C2`, so no record says
    # the file's apply finished, however new its symbols are.
    ch = _ch(
        ("code_index_state", _mark("clang", C0)),
        ("code_scip_batches", _batch("failed", commit=C1)),
        ("code_symbols", _symbol(stamped=C1)),
        ("code_index_state", _watermark("scip_commit", C2, detail=BATCH)),
    )
    _mirror(monkeypatch, {(C0, PATH): b"old", (C2, PATH): b"new"})

    assert _retire(ch) == set()
    assert ch.writes == []


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_reapply_with_edges_empties_the_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    # The same file applied again, every round in and stamped with the commit that moved
    # the watermark: the mark goes.
    ch = _ch(
        ("code_index_state", _mark("clang", C0)),
        ("code_scip_batches", _batch("applied", commit=C2)),
        ("code_symbols", _symbol(stamped=C2)),
        ("code_edges", _edge(stamped=C2)),
        ("code_index_state", _watermark("scip_commit", C2, detail=BATCH)),
    )
    _mirror(monkeypatch, {(C0, PATH): b"old", (C2, PATH): b"new"})

    assert _retire(ch) == {PATH}
    ((table, rows),) = ch.writes
    assert table == "loom.code_index_state"
    assert [(r["state_key"], r["state_value"]) for r in rows] == [(f"scip_stale:clang:{PATH}", "")]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_symbol_stamp_alone_keeps_the_mark_of_a_file_that_holds_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A symbol row of the file stamped `C1` and the watermark at `C1` — a same-commit part
    # or retry moved it there — while the file's edges still carry the mark's commit. The
    # symbol insert landing is no record that the edge insert of that apply landed: the
    # mark stays, and the file's edges are what the next apply has to stamp.
    ch = _ch(
        ("code_index_state", _mark("clang", C0)),
        ("code_symbols", _symbol(stamped=C1)),
        ("code_edges", _edge(stamped=C0)),
        ("code_index_state", _watermark("scip_commit", C1)),
    )
    _mirror(monkeypatch, {(C0, PATH): b"old", (C1, PATH): b"new"})

    assert (
        asyncio.run(CodeRepo(ch).scip_marks_retirable(ORG, NS, "clang", commit=C1, rewritten=False))
        == {}
    )
    assert _retire(ch) == set()
    assert ch.writes == []


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_an_edge_stamp_alone_keeps_the_mark_too(monkeypatch: pytest.MonkeyPatch) -> None:
    # The mirror of the case above: a round publishes the file's edges and its symbol insert
    # raises, so the symbols carry the mark's commit and the edges the watermark's. Neither
    # insert stands for the other, so this mark stays too.
    ch = _ch(
        ("code_index_state", _mark("clang", C0)),
        ("code_symbols", _symbol(stamped=C0)),
        ("code_edges", _edge(stamped=C1)),
        ("code_index_state", _watermark("scip_commit", C1)),
    )
    _mirror(monkeypatch, {(C0, PATH): b"old", (C1, PATH): b"new"})

    assert _retire(ch) == set()
    assert ch.writes == []


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_parser_tier_edge_of_the_file_is_no_edge_of_the_compiler_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The file holds an edge every indexed file has — the parser tier's — and the compiler
    # tier wrote none of it (a header of declarations). Whether the file has edges is read
    # from the compiler tier's rows: its apply had no edge to write, so its symbol row at the
    # watermark is the whole record the file can carry and the mark goes.
    ch = _ch(
        ("code_index_state", _mark("clang", C0)),
        ("code_symbols", _symbol(stamped=C1)),
        ("code_edges", _edge(stamped=C0) | {"tier": "treesitter"}),
        ("code_index_state", _watermark("scip_commit", C1)),
    )
    _mirror(monkeypatch, {(C0, PATH): b"old", (C1, PATH): b"new"})

    assert _retire(ch) == {PATH}


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_mark_with_no_row_at_the_watermarks_commit_keeps_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The namespace holds no batch row at all (they expired, or a worker applied) and the
    # file's rows were stamped at the mark's commit: the absence of a failure is no record
    # that the file was published, so the mark stays.
    ch = _ch(
        ("code_index_state", _mark("clang", C0)),
        ("code_symbols", _symbol(stamped=C0)),
        ("code_edges", _edge(stamped=C0)),
        ("code_index_state", _watermark("scip_commit", C1)),
    )
    _mirror(monkeypatch, {(C0, PATH): b"old", (C1, PATH): b"new"})

    assert _retire(ch) == set()
    assert ch.writes == []


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_file_with_no_edges_needs_only_its_symbol_stamp() -> None:
    # A file the compiler tier writes no edge of (a header of declarations, a file of
    # constants): its apply's edge insert had nothing to write, so its symbol row at the
    # watermark is the whole record the file can carry, and it is enough.
    repo = CodeRepo(
        _ch(
            ("code_index_state", _mark("clang", C0)),
            ("code_symbols", _symbol(stamped=C1)),
        )
    )
    assert asyncio.run(repo.scip_marks_retirable(ORG, NS, "clang", commit=C1, rewritten=False)) == {
        PATH: C0
    }
    assert (
        asyncio.run(repo.scip_marks_retirable(ORG, NS, "clang", commit=C2, rewritten=False)) == {}
    )


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_go_tier_retires_no_mark_while_its_record_notes_an_unfetched_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The worker passed a module it could not fetch, so a mark in it was applied by no
    # one, whatever the watermark says; the same rows with the note cleared retire.
    rows = (
        ("code_index_state", _mark("go", C0)),
        ("code_scip_batches", _batch("applied", commit=C1)),
        ("code_symbols", _symbol(stamped=C1)),
        ("code_index_state", _watermark("scip_commit_go", C1, detail=BATCH)),
    )
    _mirror(monkeypatch, {(C0, PATH): b"old", (C1, PATH): b"new"})

    noted = _ch(*rows, ("code_index_state", _health("go", "unavailable")))
    assert _retire(noted, "go", "scip_commit_go") == set()
    assert noted.writes == []

    cleared = _ch(*rows, ("code_index_state", _health("go", "ok")))
    assert _retire(cleared, "go", "scip_commit_go") == {PATH}

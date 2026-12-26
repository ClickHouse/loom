"""A Go package at the top of a repository is scoped under the top level's name `/`
(`lang_go.go_dir_scope`), so it shares no symbol id with the package of a top-level
`root/` directory: its names, the edges of a file that imports either, the language gate
that keeps its definitions for a Go caller, and the row a top-level read drops until
`root/` is read again."""

from __future__ import annotations

from server.code.app.index.ingest_parse import parse_file
from server.code.app.index.ingest_reconcile import write_symbol_diff
from server.code.app.index.ingest_stats import FileIngestStats
from server.code.domain.extract.edges_treesitter import (
    REPO_WIDE_CONFIDENCE,
    extract_edges_and_misses,
)
from server.code.domain.extract.go_implementors import go_clauses_of
from server.code.domain.extract.lang_go import go_module_index, go_package_context
from server.code.domain.extract.name_scope import (
    SCRIPT,
    defined_in_language,
    gate_name_table,
    go_package_dirs,
    qualified_name_class,
)
from server.code.domain.extract.treesitter import Symbol
from tests.unit.code_paths_kit import MemoryStore

Table = dict[str, list[tuple[str, str, str]]]

# One package clause at the top and in `root/`, and a caller importing each by its clause
_FILES = {
    "go.mod": b"module example.com/m\n",
    "conn.go": b"package ch\n\nfunc Dial() int { return 1 }\n\ntype Conn struct{}\n",
    "root/conn.go": b"package ch\n\nfunc Dial() int { return 2 }\n\ntype Conn struct{}\n",
    "cmd/top/main.go": b'package main\n\nimport "example.com/m"\n\nfunc main() {\n\tch.Dial()\n}\n',
    "cmd/nested/main.go": (
        b'package main\n\nimport "example.com/m/root"\n\nfunc main() {\n\tch.Dial()\n}\n'
    ),
}
_INDEX = go_module_index({"go.mod": _FILES["go.mod"].decode()})


def _symbols(path: str) -> list[Symbol]:
    return parse_file(path, _FILES[path]).symbols


def _table(*files: list[Symbol]) -> Table:
    """The name table of `files` as the index holds it: one row per symbol id, which a
    file read later overwrites."""
    rows: dict[str, tuple[str, str, str, str]] = {}
    for symbols in files:
        for s in symbols:
            rows[s.id] = (s.name, s.id, s.qualified_name, s.kind)
    table: Table = {}
    for name, sid, qn, kind in rows.values():
        table.setdefault(name, []).append((sid, qn, kind))
    return gate_name_table(table, "go")


def _called(path: str, table: Table) -> list[tuple[str, str, float]]:
    """The (qualified name, id, confidence) of each call `path` binds against `table`."""
    pf = parse_file(path, _FILES[path])
    packages = go_package_context(pf, _INDEX)
    ctx = {"go_packages": packages, "go_clauses": go_clauses_of(packages, table)}
    edges, _misses = extract_edges_and_misses(pf, table, None, None, ctx)
    calls = [e for e in edges if e.edge_kind == "calls"]
    return [(e.to_qualified_name, e.to_symbol_id, e.confidence) for e in calls]


def test_a_top_level_package_shares_no_id_with_its_namesake_in_a_root_directory() -> None:
    """Fails when the top level's package scope is one a directory can have: `conn.go` and
    `root/conn.go` then both scope `Dial` as `root.ch`, so it has one symbol id, whose row
    names the file read last, and a caller of either package binds that row. The
    top-level scope still reads as a script definition's, so the gate keeps it for a Go
    caller, and each importer binds the definition of the package it imports."""
    top, nested = _symbols("conn.go"), _symbols("root/conn.go")
    assert not {s.id for s in top} & {s.id for s in nested}
    assert [s.qualified_name for s in top] == ["/.ch::Dial", "/.ch::Conn"]
    assert [s.qualified_name for s in nested] == ["root.ch::Dial", "root.ch::Conn"]
    assert {qualified_name_class(s.qualified_name) for s in top} == {SCRIPT}
    table = _table(nested, top)
    assert len(table["Dial"]) == 2
    assert _called("cmd/top/main.go", table) == [("/.ch::Dial", top[0].id, 1.0)]
    assert _called("cmd/nested/main.go", table) == [("root.ch::Dial", nested[0].id, 1.0)]
    packages = go_package_context(parse_file("cmd/top/main.go", _FILES["cmd/top/main.go"]), _INDEX)
    assert packages == {"m": "/"}
    assert go_clauses_of(packages, table) == {"ch": "/"}


def test_a_top_level_package_is_go_s_where_a_go_file_sits_at_the_top() -> None:
    """Fails when the language gate reads the top level's name as a directory: a Go
    caller's repository-wide rung then drops every definition of a top-level package, as
    `root.ch` was read as a `root/` directory that holds no Go file. The top level's name
    stands for the top level, so a top-level Ruby file's names read as Go's only where a
    Go file sits at the top, as a directory's do."""
    present = {"conn.go", "cmd/top/main.go"}
    dirs = go_package_dirs(present)
    assert defined_in_language("/.ch::Dial", "go", present, dirs)
    assert defined_in_language("/.ch::Conn::Close", "go", present, dirs)
    assert not defined_in_language("root.ch::Dial", "go", present, dirs)
    nested = {"root/conn.go", "cmd/top/main.go"}
    assert not defined_in_language("/.ch::Dial", "go", nested, go_package_dirs(nested))
    assert defined_in_language("root.ch::Dial", "go", nested, go_package_dirs(nested))
    assert defined_in_language("/.app::run", "go", {"app.rb", "main.go"})
    assert not defined_in_language("/.app::run", "go", {"app.rb"})
    for lang in ("python", "typescript", "shell"):
        assert not defined_in_language("/.ch::Dial", lang, present), lang


async def test_a_top_level_read_drops_the_row_a_root_directory_shared_until_root_is_read() -> None:
    """Under the previous scope `conn.go` and `root/conn.go` gave `Dial` one key,
    `root.ch::Dial`, and the key one row, naming the file read last. A read of `conn.go`
    that names it `/.ch::Dial` tombstones that row, since the file no longer holds the key,
    and the definition of `root/conn.go` has no live row until that file is read again. A
    caller of the `root/` package derived in between finds no `Dial` in the package it
    imports, and binds the one `Dial` left, `conn.go`'s, at the repository-wide rung;
    derived again once `root/conn.go` is read, as the edge pass of the operator's second
    run derives it, it binds the `root/` definition through its import."""
    top, nested = _symbols("conn.go"), _symbols("root/conn.go")
    store = MemoryStore()

    async def read(path: str, symbols: list[Symbol], commit: str) -> None:
        stats = FileIngestStats(path=path)
        await write_symbol_diff(store, "o", "code-ns", path, symbols, commit, stats)

    def rows() -> list[dict[str, object]]:
        return store.live("code_symbols", "o", "code-ns")

    def live() -> list[tuple[str, str]]:
        return sorted((str(r["qualified_name"]), str(r["path"])) for r in rows())

    def called(path: str) -> list[tuple[str, float]]:
        table: Table = {}
        for r in rows():
            table.setdefault(str(r["name"]), []).append(
                (str(r["symbol_id"]), str(r["qualified_name"]), str(r["kind"]))
            )
        return [(qn, conf) for qn, _id, conf in _called(path, gate_name_table(table, "go"))]

    await read("root/conn.go", nested, "a" * 40)
    before = {r["qualified_name"]: r for r in rows()}
    await read("conn.go", nested, "a" * 40)  # the previous scope's parse of `conn.go`
    assert live() == [("root.ch::Conn", "conn.go"), ("root.ch::Dial", "conn.go")]
    await read("conn.go", top, "b" * 40)
    assert live() == [("/.ch::Conn", "conn.go"), ("/.ch::Dial", "conn.go")]
    assert called("cmd/top/main.go") == [("/.ch::Dial", 1.0)]
    assert called("cmd/nested/main.go") == [("/.ch::Dial", REPO_WIDE_CONFIDENCE)]
    await read("root/conn.go", nested, "b" * 40)
    assert live() == [
        ("/.ch::Conn", "conn.go"),
        ("/.ch::Dial", "conn.go"),
        ("root.ch::Conn", "root/conn.go"),
        ("root.ch::Dial", "root/conn.go"),
    ]
    assert called("cmd/nested/main.go") == [("root.ch::Dial", 1.0)]
    stamps = ("version", "created_at", "indexed_commit")
    for r in store.live("code_symbols", "o", "code-ns", path="root/conn.go"):
        was = before[r["qualified_name"]]
        assert {k: v for k, v in r.items() if k not in stamps} == {
            k: v for k, v in was.items() if k not in stamps
        }
        assert r["indexed_commit"] == "b" * 40

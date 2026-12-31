"""Dotted members and SQL objects can have different name keys for the same spelling."""

from __future__ import annotations

import pytest

from server.code.app.index.pr_overlay import symbols_named
from server.code.app.symbol.sent import _is_named
from server.code.domain.extract.treesitter import Symbol
from server.code.store.index import CodeRepo
from tests.unit.clickhouse_local import CLICKHOUSE, RecordedCH, ddl, view


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(("path", "prefix"), [("", ""), ("src/test", ""), ("", "src/")])
@pytest.mark.parametrize(
    ("written", "expected"),
    [
        ("a.b::Outer.Reader.run", "target"),
        ("a.b::Reader.Reader", "constructor"),
        ("a.b::reports.daily", "table"),
        ("a.b::Reader::run", "compiled"),
    ],
)
async def test_lookup_keeps_the_qualifier_and_reads_both_name_keys(
    written: str, expected: str, path: str, prefix: str
) -> None:
    ch = RecordedCH(
        ddl("code_symbols"),
        ddl("code_symbol_names"),
        view("code_symbol_names_mv"),
        """
        INSERT INTO loom.code_symbols (org, namespace, tier, qualified_name, symbol_id, name, path)
        VALUES
            ('o', 'n', 'treesitter', 'a.b::Outer.Reader.run', 'target', 'run', 'src/test'),
            ('o', 'n', 'treesitter', 'a.b::Outer.Writer.run', 'writer', 'run', 'src/test'),
            ('o', 'n', 'treesitter', 'b.c::Outer.Reader.run', 'other', 'run', 'src/test'),
            ('o', 'n', 'treesitter', 'run', 'free', 'run', 'src/test'),
            ('o', 'n', 'treesitter', 'a.b::Reader.Reader', 'constructor', 'Reader', 'src/test'),
            ('o', 'n', 'treesitter', 'a.b::reports.daily', 'table', 'reports.daily', 'src/test'),
            ('o', 'n', 'scip', 'a.b::Reader::run', 'compiled', 'run', 'src/test')
        """,
    )
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    (row,) = await repo.symbols_by_name("o", "n", written, path=path, path_prefix=prefix)
    assert (row["symbol_id"], row["qualified_name"]) == (expected, written)
    assert len(ch.answers) == (2 if prefix else 1)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("receipt.save", {"/receipt.py::save", "receipt::save"}),
        ("receipt::save", {"/receipt.py::save", "receipt::save"}),
        ("/receipt.py::save", {"/receipt.py::save"}),
        ("py.save", {"/py.py::save"}),
        ("receipt.Item.save", {"/receipt.py::Item::save"}),
        ("Item::save", {"/receipt.py::Item::save"}),
    ],
)
def test_sent_files_and_prs_find_root_python_names_alongside_native_names(
    query: str, expected: set[str]
) -> None:
    symbols = [
        Symbol(q, "save", "function", "()", path, 1, 1)
        for q, path in (
            ("receipt::save", "receipt.cpp"),
            ("/receipt.py::save", "receipt.py"),
            ("/receipt.py::Item::save", "receipt.py"),
            ("/py.py::save", "py.py"),
            ("pkg.receipt::save", "pkg/receipt.py"),
        )
    ]
    assert {s.qualified_name for s in symbols_named(symbols, query)} == expected
    assert {
        s.qualified_name
        for s in symbols
        if _is_named({"qualified_name": s.qualified_name, "name": s.name, "kind": s.kind}, query)
    } == expected


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_index_matches_root_imports_without_treating_the_extension_as_a_module() -> None:
    ch = RecordedCH(
        ddl("code_symbols"),
        ddl("code_symbol_names"),
        view("code_symbol_names_mv"),
        """
        INSERT INTO loom.code_symbols (org, namespace, tier, qualified_name, symbol_id, name, path)
        VALUES
            ('o', 'n', 'treesitter', '/receipt.py::save', 'root', 'save', 'receipt.py'),
            ('o', 'n', 'treesitter', 'receipt::save', 'native', 'save', 'receipt.cpp'),
            ('o', 'n', 'treesitter', 'pkg.receipt::save', 'nested', 'save', 'pkg/receipt.py'),
            ('o', 'n', 'treesitter', '/py.py::save', 'py', 'save', 'py.py'),
            ('o', 'n', 'treesitter', '/receipt.py::load', 'receipt_load', 'load', 'receipt.py'),
            ('o', 'n', 'treesitter', '/py.py::load', 'py_load', 'load', 'py.py')
        """,
    )
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    for written in ("receipt.save", "receipt::save"):
        rows = await repo.symbols_by_name("o", "n", written)
        assert {r["symbol_id"] for r in rows} == {"root", "native"}
        (row,) = await repo.symbols_by_name("o", "n", written, path="receipt.py")
        assert row["symbol_id"] == "root"
    (row,) = await repo.symbols_by_name("o", "n", "py.save")
    assert row["symbol_id"] == "py"
    # If both roots matched py.load, LIMIT BY would keep only one of them.
    rows = await repo.symbols_named("o", "n", ["load"], qualified=["py.load"], per_name=1)
    assert {r["path"] for r in rows} == {"receipt.py", "py.py"}

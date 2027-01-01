"""Dotted members and SQL objects can have different name keys for the same spelling."""

from __future__ import annotations

import pytest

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

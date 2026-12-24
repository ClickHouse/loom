"""The `code_symbols` reads a path list selects find the keys of the rows that pass first,
without FINAL, then read those keys under FINAL (`final_reads.keyed_by_index`). A key's
versions may name different paths, so the rows below sit in unmerged parts: keys that moved
out of a file and into it, a tombstone, a kind that changed and a compiler-tier key that
moved, among filler keys spread over several granules. Each read returns the rows the keys
work out to, and the same rows as its plain read (its conditions alone under FINAL); with
exact mode off, the plain read returns a key that moved out of the path, so the parts hold
the case; the FINAL read takes its keys off the primary index."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.store.index import CodeRepo, bundle, files, symbols
from server.code.store.index.sql import EXACT_OFF
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, ddl_less_vector_codec, run

local_only = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

A, B = "src/a.py", "src/b.py"
_COLS = "org, namespace, tier, qualified_name, symbol_id, name, kind, path, start_line, end_line"
_TYPES = (
    "org String, namespace String, tier String, qualified_name String, symbol_id String, "
    "name String, kind String, path String, start_line UInt32, end_line UInt32"
)


def _rows(version: int, rows: list[tuple[str, str, str, str]], *, dead: bool = False) -> str:
    """Version `version` of (tier, qualified name, kind, path) rows, each key's id its name."""
    values = ", ".join(
        f"('o', 'n', '{tier}', '{qn}', '{qn}', '{qn}', '{kind}', '{path}', 1, 9)"
        for tier, qn, kind, path in rows
    )
    tomb = "toDateTime(1)" if dead else "NULL"
    return (
        f"INSERT INTO loom.code_symbols ({_COLS}, tombstoned_at, version) "
        f"SELECT *, {tomb}, {version} FROM (SELECT * FROM values('{_TYPES}', {values}))"
    )


def _filler() -> str:
    """3,000 keys of 30 other files, `f0000` to `f2999`: 2,000 sort before `f1_out` and the
    rest between it and `f2_dead`, so the table spans several granules."""
    return (
        f"INSERT INTO loom.code_symbols ({_COLS}, version) "
        "SELECT 'o', 'n', 'treesitter', concat('f', leftPad(toString(number), 4, '0')), "
        "concat('f', toString(number)), 'x', 'function', "
        "concat('src/fill', toString(number % 30), '.py'), 1, 9, 1 "
        "FROM numbers(3000)"
    )


T, S = "treesitter", "scip"
SETUP = [
    ddl("code_symbols"),
    ddl_less_vector_codec("code_chunks"),
    "SYSTEM STOP MERGES loom.code_symbols",
    _filler(),
    _rows(
        1,
        [
            (T, "f1_out", "function", A),
            (T, "f2_dead", "function", A),
            (T, "f3_kept", "function", A),
            (T, "f4_in", "function", B),
            (T, "f5_kind", "function", A),
            (S, "f6_scip", "function", A),
            (S, "f7_scip_in", "function", B),
        ],
    ),
    # each key's new version in a part of its own, so a moved key's (f1_out, f4_in,
    # f7_scip_in) is in a part a read of its old path passes over
    _rows(2, [(T, "f1_out", "function", B)]),
    _rows(2, [(T, "f4_in", "function", A)]),
    _rows(2, [(S, "f7_scip_in", "function", A)]),
    _rows(2, [(T, "f5_kind", "variable", A)]),
    _rows(2, [(T, "f2_dead", "function", A)], dead=True),
]


def _plain(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each read with its conditions alone under FINAL, no key read."""
    for module in (symbols, bundle, files):
        monkeypatch.setattr(module, "keyed_by_index", lambda _table, _keys, where: f" AND {where}")


async def _reads(repo: CodeRepo, path: str) -> dict[str, Any]:
    """Every read for one path, so a moved key's newer version, under the other path, is
    in a part this path's index passes over."""
    functions = await repo.functions_for_paths("o", "n", [path], with_revision=True)
    by_path, _ = await repo.outline_rows_for_paths(
        "o", "n", [path], kinds=("function", "method"), max_rows=100
    )
    outline = await repo.outline_for_path("o", "n", path)
    digests, _ = await repo.definition_capture("o", "n", [path], "m", T)
    return {
        "functions": sorted(r["qualified_name"] for r in functions),
        "outline": sorted(r["qualified_name"] for r in outline),
        "outline_rows": sorted(r["qualified_name"] for r in by_path.get(path, [])),
        "capture": digests,
    }


@local_only
@pytest.mark.parametrize(
    "path, names, captured",
    [(A, ["f3_kept", "f4_in", "f6_scip", "f7_scip_in"], 3), (B, ["f1_out"], 1)],
)
async def test_each_read_answers_as_its_plain_read_does_under_final(
    monkeypatch: pytest.MonkeyPatch, path: str, names: list[str], captured: int
) -> None:
    found = await _reads(CodeRepo(LocalCH(*SETUP)), path)
    assert found["functions"] == found["outline"] == found["outline_rows"] == names
    # No chunk rows, and the tier's live definitions the path holds.
    assert list(found["capture"]) == [path]
    assert found["capture"][path].startswith(f"-:{captured}:")
    _plain(monkeypatch)
    assert await _reads(CodeRepo(LocalCH(*SETUP)), path) == found


@local_only
async def test_the_plain_read_without_exact_mode_returns_a_key_that_moved_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _plain(monkeypatch)
    recorder = _Recorder()
    await CodeRepo(recorder).functions_for_paths("o", "n", [A])
    ((sql, params),) = recorder.calls
    rows = run(SETUP, f"{sql} {EXACT_OFF}", params)
    assert "f1_out" in {r["qualified_name"] for r in rows}


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.calls.append((sql, dict(params or {})))
        return []


@local_only
async def test_the_final_read_takes_its_keys_off_the_primary_index() -> None:
    recorder = _Recorder()
    await CodeRepo(recorder).functions_for_paths("o", "n", [A])
    ((sql, params),) = recorder.calls
    plan = "\n".join(r["explain"] for r in run(SETUP, "EXPLAIN indexes = 1 " + sql, params))
    primary = plan.split("PrimaryKey", 1)[1].split("Condition:", 1)[0]
    assert "qualified_name" in primary and "symbol_id" in primary

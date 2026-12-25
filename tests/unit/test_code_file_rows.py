"""`file_rows_for_paths` reads every path's file row in one statement, so each granule is
read once however many of the paths fall in it. The list is bound by `ch_params.one_of`, and
a list one parameter carries keeps the statement it had."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.store.index import CodeRepo
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl


class _Recorder:
    """Records each statement and its parameters; answers no rows."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.calls.append((sql, dict(params or {})))
        return []


def _paths(n: int) -> list[str]:
    return [f"tests/queries/0_stateless/{i:05d}_a_long_enough_test_name_{i}.sql" for i in range(n)]


@pytest.mark.asyncio
async def test_a_short_list_is_one_parameter() -> None:
    ch = _Recorder()
    await CodeRepo(ch).file_rows_for_paths("o", "n", ["b.py", "", "a.py", "b.py"])  # type: ignore[arg-type]
    ((sql, params),) = ch.calls
    assert "path IN {paths:Array(String)}" in sql
    assert params == {"org": "o", "ns": "n", "paths": ["b.py", "a.py"]}


@pytest.mark.asyncio
async def test_a_long_list_is_one_statement_over_several_parameters() -> None:
    ch = _Recorder()
    wanted = _paths(2000)
    await CodeRepo(ch).file_rows_for_paths("o", "n", wanted)  # type: ignore[arg-type]
    ((sql, params),) = ch.calls
    lists = [v for k, v in params.items() if k.startswith("paths")]
    assert len(lists) > 1
    assert [p for some in lists for p in some] == wanted
    assert " OR " in sql


@pytest.mark.asyncio
async def test_no_path_reads_nothing() -> None:
    ch = _Recorder()
    assert await CodeRepo(ch).file_rows_for_paths("o", "n", ["", ""]) == {}  # type: ignore[arg-type]
    assert not ch.calls


def _file(path: str, *, ns: str = "n", gone: bool = False) -> str:
    tomb = "now()" if gone else "NULL"
    return (
        "INSERT INTO loom.code_files (org, namespace, path, lang, loc, chunk_count, "
        f"tombstoned_at) VALUES ('o', '{ns}', '{path}', 'sql', 7, 2, {tomb})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_every_live_path_of_a_long_list_answers() -> None:
    wanted = _paths(2000)
    # Live paths in each of the three parameters the list is bound in, the middle one beside
    # a tombstoned path.
    live, gone = wanted[0], wanted[1000]
    ch = LocalCH(
        ddl("code_files"),
        _file(live),
        _file(wanted[1001]),
        _file(wanted[-1]),
        _file(gone, gone=True),
        _file(wanted[1], ns="other"),
    )
    rows = await CodeRepo(ch).file_rows_for_paths("o", "n", wanted)  # type: ignore[arg-type]
    assert set(rows) == {live, wanted[1001], wanted[-1]}
    assert rows[live]["loc"] == 7 and rows[live]["chunk_count"] == 2

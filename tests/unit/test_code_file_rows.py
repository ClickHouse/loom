"""`file_rows_for_paths` reads every path's file row in one statement, so each granule is
read once however many of the paths fall in it. The list is bound by `ch_params.one_of`, and
a list one parameter carries is one `path IN {paths:Array(String)}` term."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.store.index import CodeRepo
from server.core import ch_params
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
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    assert await repo.file_rows_for_paths("o", "n", []) == {}
    assert await repo.file_rows_for_paths("o", "n", ["", ""]) == {}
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
    first, middle, last = ch_params.one_of("path", wanted, "paths")[1].values()
    # A live path in each parameter the list is bound in, the middle one beside a tombstoned
    # path, another namespace's row of a path it names, and a live path the list does not
    # name, which a read without the path filter would return.
    live = [first[0], middle[1], last[-1]]
    ch = LocalCH(
        ddl("code_files"),
        *(_file(path) for path in live),
        _file("outside.sql"),
        _file(middle[0], gone=True),
        _file(first[1], ns="other"),
    )
    rows = await CodeRepo(ch).file_rows_for_paths("o", "n", wanted)  # type: ignore[arg-type]
    assert set(rows) == set(live)
    assert rows[live[0]]["loc"] == 7 and rows[live[0]]["chunk_count"] == 2


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_path_answers_the_commit_its_newest_live_row_was_written_at() -> None:
    """What the commit walk asks before it writes a file (`newer_content`): the newest row's
    commit, all 40 characters, and nothing for a path whose newest row is a tombstone."""
    older, newer = "a" * 40, "b" * 40

    def row(path: str, commit: str, version: int, gone: bool = False) -> str:
        tomb = "now()" if gone else "NULL"
        return (
            "INSERT INTO loom.code_files (org, namespace, path, lang, indexed_commit, "
            f"tombstoned_at, version) VALUES ('o', 'n', '{path}', 'py', '{commit}', {tomb}, "
            f"{version})"
        )

    ch = LocalCH(
        ddl("code_files"),
        row("a.py", older, 1),
        row("a.py", newer, 2),
        row("b.py", older, 1),
        row("b.py", older, 2, gone=True),
    )
    rows = await CodeRepo(ch).file_rows_for_paths("o", "n", ["a.py", "b.py"])  # type: ignore[arg-type]
    assert {path: r["indexed_commit"] for path, r in rows.items()} == {"a.py": newer}

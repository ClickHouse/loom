"""A store reclaim or purge is done when the rows are gone, not when the delete returned.

ClickHouse skips a mutation or a lightweight delete silently on parts a restore brought
back (issue 122940): the statement returns, the rows stay. The reclaim recounts what it
deleted and raises `StoreRowsRemain` with the table names, so the sweep or the erasure
does not record done over rows that stay and runs the step again.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.code.store.index.store_control import StoreControlStatements
from server.code.store.index.store_reclaim import StoreReclaimMixin, StoreRowsRemain


class _Ch:
    """A client whose tables hold `rows` per table; a DELETE empties the table when
    `deletes_take`, and reports done without touching it otherwise."""

    def __init__(self, rows: dict[str, int], *, deletes_take: bool) -> None:
        self.rows = dict(rows)
        self.deletes_take = deletes_take
        self.deleted: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        return [{"table": t.removeprefix("loom.")} for t in self.rows if "code_chunks" in t]

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
        table = sql.split(" FROM ", 1)[1].split()[0]
        return {"n": self.rows.get(table, 0)}

    async def execute(self, sql: str, params: Any = None) -> None:
        table = sql.split("DELETE FROM ", 1)[1].split()[0]
        self.deleted.append(table)
        if self.deletes_take:
            self.rows[table] = 0


class _Repo(StoreControlStatements, StoreReclaimMixin):
    """The mixins this suite's statements come from (a `CodeRepo` composes them)."""


def _repo(ch: _Ch) -> _Repo:
    repo = _Repo.__new__(_Repo)
    repo._ch = ch  # type: ignore[attr-defined]
    return repo


class _Seq:
    """What `sequential_reads` is: a counter of the blocks the code is inside."""

    depth = 0

    def __enter__(self) -> None:
        _Seq.depth += 1

    def __exit__(self, *a: Any) -> None:
        _Seq.depth -= 1


class _SeqCh(_Ch):
    def __init__(self, *a: Any, **k: Any) -> None:
        super().__init__(*a, **k)
        self.counted_inside: list[bool] = []

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
        if "count()" in sql and "SELECT" in sql:
            self.counted_inside.append(_Seq.depth > 0)
        return await super().query_one(sql, params)


@pytest.mark.asyncio
async def test_the_pre_delete_counts_of_state_and_intents_read_sequentially(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lagging replica answering 0 would skip the delete the count decides; the recount
    that follows already reads sequentially, so the first count must too."""
    from server.code.store.index import store_control, store_reclaim

    monkeypatch.setattr(store_reclaim, "sequential_reads", lambda: _Seq())
    monkeypatch.setattr(store_control, "sequential_reads", lambda: _Seq())
    ch = _SeqCh(
        {"loom.code_index_state": 2, "loom.code_store_term_df": 0, "loom.code_store_intents": 3},
        deletes_take=True,
    )
    repo = _repo(ch)
    await repo.delete_store_state("o", "crs-s")
    await repo.delete_store_intents("o", "crs-s")
    assert ch.counted_inside[0] is True and ch.counted_inside[-1] is True
    assert ch.counted_inside.count(False) == 0


_ROWS = {"loom.code_chunks": 4, "loom.code_chunks_prefix": 0, "loom.code_chunk_members": 3}


@pytest.mark.asyncio
async def test_a_reclaim_whose_delete_took_returns_what_it_counted() -> None:
    ch = _Ch(_ROWS, deletes_take=True)
    counted = await _repo(ch).reclaim_store_rows("o", "crs-s", 10, 60.0)
    assert counted == {"loom.code_chunks": 4, "loom.code_chunks_prefix": 0}
    assert ch.deleted == ["loom.code_chunks"]


@pytest.mark.asyncio
async def test_a_reclaim_whose_delete_reports_done_and_leaves_rows_does_not_finish(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ch = _Ch(_ROWS, deletes_take=False)
    with caplog.at_level("WARNING"), pytest.raises(StoreRowsRemain) as left:
        await _repo(ch).reclaim_store_rows("o", "crs-s", 10, 60.0)
    assert left.value.tables == ["loom.code_chunks"]
    assert "loom.code_chunks" in caplog.text


@pytest.mark.asyncio
async def test_a_purge_of_a_store_names_the_tables_that_kept_rows() -> None:
    ch = _Ch(_ROWS, deletes_take=False)
    with pytest.raises(StoreRowsRemain) as left:
        await _repo(ch).drop_store_content("o", "crs-s")
    assert left.value.tables == ["loom.code_chunks"]
    ok = _Ch(_ROWS, deletes_take=True)
    assert await _repo(ok).drop_store_content("o", "crs-s") == {
        "loom.code_chunks": 4,
        "loom.code_chunks_prefix": 0,
    }
    assert ok.rows["loom.code_chunk_members"] == 0


@pytest.mark.asyncio
async def test_a_member_delete_that_did_not_take_is_not_done() -> None:
    ch = _Ch(_ROWS, deletes_take=False)
    with pytest.raises(StoreRowsRemain) as left:
        await _repo(ch).drop_member_rows("o", "code-x")
    assert left.value.tables == ["loom.code_chunk_members"]

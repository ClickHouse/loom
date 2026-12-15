"""A round's buffered writes of a store member (`RoundReads.flush`, `RoundReads.insert_rows`).

A member's chunk change is two writes: the store rows it adds (`code_chunks`) and the member
rows that name them (`code_chunk_members`, `store_write.write_chunk_rows`). A reader that
finds a member row must find its chunk, so a flush writes the store rows first whatever order
the round's files buffered them in (a file that only adopts buffers member rows before the
next file's fresh chunks), and a member row that lands drops what the round read about its
path as a chunk row does.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.index.round_reads import RoundReads

CHUNKS, MEMBERS = "code_chunks", "code_chunk_members"


def _chunk(path: str, cid: str) -> dict[str, Any]:
    return {"path": path, "chunk_id": cid, "embedding_model": "m"}


def _member(path: str, cid: str) -> dict[str, Any]:
    return {"path": path, "chunk_id": cid}


class _Repo:
    def __init__(self, fail_on: str = "") -> None:
        self.inserts: list[str] = []
        self.fail_on = fail_on
        self.reads: list[str] = []

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        if table == self.fail_on:
            raise RuntimeError(f"{table} refused")
        self.inserts.append(table)

    async def chunks_of_path(
        self, org: str, ns: str, path: str, *, limit: int = 400
    ) -> list[dict[str, Any]]:
        self.reads.append(path)
        return [{"path": path, "chunk_id": f"read-{len(self.reads)}"}]

    async def live_chunk_index_for_path(
        self, org: str, ns: str, path: str, model: str
    ) -> list[dict[str, Any]]:
        self.reads.append(f"index:{path}")
        return [{"path": path, "chunk_id": f"index-{len(self.reads)}"}]


async def _round_whose_first_file_only_adopts(reads: RoundReads) -> None:
    await reads.insert_rows(MEMBERS, [_member("a.py", "adopted")])
    await reads.insert_rows(CHUNKS, [_chunk("b.py", "fresh")])
    await reads.insert_rows(MEMBERS, [_member("b.py", "fresh")])


async def test_a_flush_writes_the_store_rows_before_the_member_rows_that_name_them() -> None:
    repo = _Repo()
    reads = RoundReads(repo, "o", "ns")
    await _round_whose_first_file_only_adopts(reads)
    await reads.flush()
    assert repo.inserts == [CHUNKS, MEMBERS]


async def test_a_store_row_that_fails_to_land_leaves_no_member_row_naming_it() -> None:
    repo = _Repo(fail_on=CHUNKS)
    reads = RoundReads(repo, "o", "ns")
    await _round_whose_first_file_only_adopts(reads)
    with pytest.raises(RuntimeError):
        await reads.flush()
    assert repo.inserts == [], "no member row was written"
    assert reads.unwritten == {CHUNKS: 1, MEMBERS: 2}


async def test_the_other_tables_keep_the_order_they_were_first_written_in() -> None:
    repo = _Repo()
    reads = RoundReads(repo, "o", "ns")
    await reads.insert_rows("code_files", [{"path": "a.py"}])
    await reads.insert_rows(MEMBERS, [_member("a.py", "x")])
    await reads.insert_rows("code_symbols", [{"path": "a.py", "name": "f"}])
    await reads.insert_rows(CHUNKS, [_chunk("a.py", "y")])
    await reads.flush()
    assert repo.inserts == ["code_files", "code_symbols", CHUNKS, MEMBERS]


@pytest.mark.parametrize("table", [CHUNKS, MEMBERS])
async def test_a_chunk_or_member_row_for_a_path_drops_what_the_round_read_of_its_chunks(
    table: str,
) -> None:
    repo = _Repo()
    reads = RoundReads(repo, "o", "ns")
    first = await reads.chunks_of_path("o", "ns", "a.py")
    assert await reads.chunks_of_path("o", "ns", "a.py") == first, "the second read is the cache"
    reads.cache_chunk_index("a.py", "m", [{"chunk_id": "cached"}])
    await reads.insert_rows(
        table, [_chunk("a.py", "z") if table == CHUNKS else _member("a.py", "z")]
    )
    assert await reads.chunks_of_path("o", "ns", "a.py") != first, "read again, not from the cache"
    assert await reads.live_chunk_index_for_path("o", "ns", "a.py", "m") != [{"chunk_id": "cached"}]


async def test_the_store_mark_is_read_without_flushing_the_round() -> None:
    """The mark is store state no buffered row of the round carries: reading it from a
    file's adoption or inside the store lease must not write the round's buffer."""

    class _Marked(_Repo):
        async def store_mark(self, org: str, store: str) -> str:
            return f"{org}/{store}"

    repo = _Marked()
    reads = RoundReads(repo, "o", "ns")
    await reads.insert_rows(CHUNKS, [_chunk("a.py", "c")])
    assert await reads.store_mark("o", "crs-r") == "o/crs-r"
    assert repo.inserts == [] and reads.flushes == 0

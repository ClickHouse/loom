"""The write of a file's chunk rows: a branch with rows of its own writes them as it always
has; a shared branch writes its member rows first, then the store rows of the new chunks."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.domain.index import repos
from server.code.store.index import content_store
from server.code.store.index.rows import build_row

STORE = "crs-0123456789abcdef01234567"


class _Repo:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[dict[str, Any]]]] = []

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.calls.append((table, rows))


def _chunk(ns: str, chunk_id: str, **over: Any) -> dict[str, Any]:
    return build_row("code_chunks", org="o", namespace=ns, path="a.py", chunk_id=chunk_id, **over)


async def test_a_branch_with_rows_of_its_own_writes_one_insert_as_before() -> None:
    repo = _Repo()
    new, moved, gone = _chunk("n", "1"), _chunk("n", "2"), _chunk("n", "3")
    await content_store.write_chunk_rows(repo, "o", "n", new=[new], moved=[moved], gone=[gone])
    assert repo.calls == [("code_chunks", [new, moved, gone])]


async def test_a_shared_branch_writes_members_first_and_the_store_rows_of_new_chunks_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(repos, "_content_stores", {("o", "n"): STORE})
    repo = _Repo()
    new, moved = _chunk("n", "1", version=5), _chunk("n", "2", version=5)
    gone = _chunk("n", "3", tombstoned_at=new["created_at"])
    await content_store.write_chunk_rows(repo, "o", "n", new=[new], moved=[moved], gone=[gone])
    (t1, members), (t2, store) = repo.calls
    assert (t1, t2) == ("code_chunk_members", "code_chunks")
    assert [m["chunk_id"] for m in members] == ["1", "2", "3"]
    assert members[2]["tombstoned_at"] is not None
    assert [(r["namespace"], r["chunk_id"]) for r in store] == [(STORE, "1")]
    assert new["namespace"] == "n", "the caller's row is not changed"

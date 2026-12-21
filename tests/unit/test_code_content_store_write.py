"""The write of a file's chunk rows: a branch with rows of its own writes them as it always
has; a shared branch writes its member rows first, then the store rows of the new chunks."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.domain.index import repos
from server.code.store.index import content_store
from server.code.store.index.rows import build_row

STORE = "crs-0123456789abcdef01234567"


class _Ch:
    """A store that holds no embedded row of a chunk."""

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        return []


class _Repo:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[dict[str, Any]]]] = []
        self._ch = _Ch()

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


async def test_a_chunk_without_a_vector_is_the_stores_own_row_again_where_the_store_holds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(repos, "_content_stores", {("o", "n"): STORE})
    repo = _Repo()
    held = _chunk(STORE, "1", embedding=[1.0, 0.0], embedding_dim=2, content="held", version=1)

    async def query_all(sql: str, params: Any = None) -> list[dict[str, Any]]:
        return [held]

    repo._ch.query_all = query_all  # type: ignore[method-assign]
    stub = _chunk("n", "1", version=9, content="held")
    unembedded = _chunk("n", "2", version=9, embed_last_error="unembedded by design: reference")
    await content_store.write_chunk_rows(repo, "o", "n", new=[stub, unembedded])

    (_members, _), (_t2, store) = repo.calls
    assert [(r["chunk_id"], r["embedding_dim"], r["version"]) for r in store] == [
        ("1", 2, 9),
        ("2", 0, 9),
    ], "the vector stays, under the new version; a chunk unembedded on purpose is as it was"

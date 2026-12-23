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
    with content_store.routed("o", "n", STORE):
        await content_store.write_chunk_rows(repo, "o", "n", new=[new], moved=[moved], gone=[gone])
    (t1, members), (t2, store) = repo.calls
    assert (t1, t2) == ("code_chunk_members", "code_chunks")
    assert [m["chunk_id"] for m in members] == ["1", "2", "3"]
    assert members[2]["tombstoned_at"] is not None
    assert [(r["namespace"], r["chunk_id"]) for r in store] == [(STORE, "1")]
    assert new["namespace"] == "n", "the caller's row is not changed"


async def test_a_chunk_without_a_vector_is_written_as_it_is_and_reads_nothing_of_the_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(repos, "_content_stores", {("o", "n"): STORE})
    repo = _Repo()

    async def query_all(sql: str, params: Any = None) -> list[dict[str, Any]]:
        raise AssertionError("a write reads nothing of the store")

    repo._ch.query_all = query_all  # type: ignore[method-assign]
    stub = _chunk("n", "1", version=9, content="held")
    unembedded = _chunk("n", "2", version=9, embed_last_error="unembedded by design: reference")
    with content_store.routed("o", "n", STORE):
        await content_store.write_chunk_rows(repo, "o", "n", new=[stub, unembedded])

    (_members, _), (_t2, store) = repo.calls
    assert [(r["chunk_id"], r["embedding_dim"], r["version"]) for r in store] == [
        ("1", 0, 9),
        ("2", 0, 9),
    ], "the rank of a row without a vector is the store's, at the insert"


def test_a_row_with_a_vector_or_a_tombstone_outranks_any_row_without_one() -> None:
    now = 1_797_000_000_000_000_000
    stub = {"version": now + 10**12, "embedding_dim": 0, "tombstoned_at": None}
    vector = {"version": now, "embedding_dim": 3072, "tombstoned_at": None}
    gone = {"version": now, "embedding_dim": 0, "tombstoned_at": "2026-12-21"}
    marked = {**stub, "embed_last_error": "unembedded by design: reference (embed_exclude)"}
    older = {**stub, "version": now}
    assert content_store.ranked_version(marked) == stub["version"]
    assert content_store.ranked_version(older) > content_store.ranked_version(marked), (
        "a stub a branch wants embedded ranks above a newer one written with the marker"
    )
    assert content_store.ranked_version(stub) & content_store.CLOCK == stub["version"]
    assert content_store.ranked_version(vector) > content_store.ranked_version(stub)
    assert content_store.ranked_version(gone) > content_store.ranked_version(stub)
    newer = {**vector, "version": now + 1}
    assert content_store.ranked_version(newer) > content_store.ranked_version(vector)
    assert content_store.ranked_version(
        {**vector, "version": content_store.ranked_version(vector)}
    ) == (content_store.ranked_version(vector)), "ranking a ranked version again changes nothing"

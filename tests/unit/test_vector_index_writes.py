"""The index row of a chunk goes in before the chunk, in every statement that makes a
chunk live (`server/knowledge/app/chunk_writes.py`), through a recording client.

A defect these fail on: a chunk written with no index row to a namespace whose method
is `hnsw`, a chunk written after its index insert failed, an index insert that builds
its graph inside the write, an index row for a vector the index cannot hold, an index
row that drops a chunk's identity columns, and an index turned on by a state nobody
could read. CH-free; the statements run on a real ClickHouse in
tests/integration/test_vector_index_writes.py.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError
from server.knowledge.app import chunk_writes, vector_index_state
from server.knowledge.domain import vector_index
from server.knowledge.store import vector_index as vector_index_repo

MODEL, WIDTH = "fake-ngram-4", 4


class _Embedder:
    model_name, dim = MODEL, WIDTH


class _CH:
    """Records every statement in order, with its settings; answers the state read
    with `state` and fails the statements whose text or table holds `failing`."""

    _client = object()  # connected, as the state cache checks

    def __init__(self, state: list[dict[str, Any]] | Exception, failing: str = "") -> None:
        self.state, self.failing = state, failing
        self.calls: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
        self.rows: dict[str, list[dict[str, Any]]] = {}

    def _record(self, kind: str, text: str, params: Any, settings: Any) -> None:
        self.calls.append((kind, text, dict(params or {}), dict(settings or {})))
        if self.failing and self.failing in text:
            raise RuntimeError("the statement failed")

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self._record("read", sql, params, None)
        if "FROM loom.chunk_vector_state" in sql:
            if isinstance(self.state, Exception):
                raise self.state
            return self.state
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self._record("read", sql, params, None)
        return {"here": 1, "there": 1}  # a move's count of what it copied

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> None:
        self._record("execute", sql, params, settings)

    async def insert(self, table: str, rows: Any, settings: Any = None, **_: Any) -> None:
        self._record("insert", table, None, settings)
        self.rows.setdefault(table, []).extend(dict(r) for r in rows)

    def writes(self) -> list[str]:
        """The table each write statement targets, in order."""
        out = []
        for kind, text, _, _ in self.calls:
            if kind == "insert":
                out.append(text)
            elif kind == "execute":
                out.append(text.split()[2] if text.startswith("INSERT INTO") else text.split()[0])
        return out


def _method(namespace: str, value: str = vector_index.HNSW) -> dict[str, Any]:
    return {"namespace": namespace, "slot": "method", "value": value, "detail": "{}"}


def _chunk(namespace: str = "docs", idx: int = 0, **over: Any) -> dict[str, Any]:
    row = {
        "org": "o",
        "namespace": namespace,
        "source_uri": "doc://a",
        "chunk_idx": idx,
        "content": "text",
        "doc_version": 7,
        "embedding_model": MODEL,
        "embedding_dim": WIDTH,
        "embedding": [0.5] * WIDTH,
        "agent": "writer",
        "user_id": "alice",
        "session_id": "s1",
        "actor": "user:alice",
        "source_class": "user",
    }
    return {**row, **over}


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch):
    def _install(ch: _CH) -> _CH:
        vector_index_state.reset_cache()
        monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
        monkeypatch.setattr(chunk_writes, "get_embedder", lambda: _Embedder())
        return ch

    yield _install
    vector_index_state.reset_cache()


async def test_the_index_row_is_inserted_before_the_chunk(install: Any) -> None:
    """A namespace whose method is `hnsw` gets the index row first, in an insert that
    leaves the graph to a merge; the row is the chunk's key, identity and vector."""
    ch = install(_CH([_method("docs")]))
    rows = [_chunk(idx=0), _chunk(idx=1)]

    assert await chunk_writes.insert_chunks(rows) == 2  # type: ignore[arg-type]

    assert ch.writes() == ["loom.chunk_vectors", "loom.chunks"]
    index_insert = next(c for c in ch.calls if c[1] == "loom.chunk_vectors")
    assert index_insert[3]["materialize_skip_indexes_on_insert"] == 0
    assert index_insert[3]["async_insert"] == 0
    assert ch.rows["loom.chunk_vectors"] == [
        {
            "org": "o",
            "namespace": "docs",
            "embedding_model": MODEL,
            "source_uri": "doc://a",
            "chunk_idx": idx,
            "doc_version": 7,
            "agent": "writer",
            "user_id": "alice",
            "session_id": "s1",
            "embedding": [0.5] * WIDTH,
        }
        for idx in (0, 1)
    ]
    assert ch.rows["loom.chunks"] == rows


async def test_a_failed_index_insert_fails_the_write_and_no_chunk_is_inserted(
    install: Any,
) -> None:
    ch = install(_CH([_method("docs")], failing="loom.chunk_vectors"))
    with pytest.raises(BackendUnavailableError) as refused:
        await chunk_writes.insert_chunks([_chunk()])  # type: ignore[list-item]
    assert refused.value.status_code == 503
    assert str(refused.value) == (
        "The namespace's vector index could not be written. Retry, or set the namespace's "
        "document vector search method to brute_force."
    )
    assert "loom.chunks" not in ch.writes() and "loom.chunks" not in ch.rows


async def test_a_namespace_without_the_method_inserts_chunks_only(install: Any) -> None:
    """No method row, a `brute_force` row and another namespace's `hnsw` row all leave
    the write as one chunk insert; the state is read once for the three batches."""
    ch = install(_CH([_method("docs", vector_index.BRUTE_FORCE), _method("other")]))
    for namespace in ("docs", "plain", "docs"):
        await chunk_writes.insert_chunks([_chunk(namespace)])  # type: ignore[list-item]
    assert ch.writes() == ["loom.chunks"] * 3
    assert [c[0] for c in ch.calls].count("read") == 1


async def test_rows_of_another_model_or_width_get_no_index_row(install: Any) -> None:
    """ClickHouse refuses a whole insert that carries a vector of another width, and a
    partition holds one model: such a chunk is written without an index row."""
    ch = install(_CH([_method("docs")]))
    rows = [
        _chunk(idx=0),
        _chunk(idx=1, embedding_model="older-model"),
        _chunk(idx=2, embedding_dim=2, embedding=[0.5, 0.5]),
        _chunk(idx=3, embedding=[0.5]),  # a vector shorter than the width it declares
        _chunk("plain", idx=4),  # a namespace without the method, in the same batch
    ]
    await chunk_writes.insert_chunks(rows)  # type: ignore[arg-type]
    assert [r["chunk_idx"] for r in ch.rows["loom.chunk_vectors"]] == [0]
    assert len(ch.rows["loom.chunks"]) == 5

    # a batch with no row the index holds issues no index insert
    ch = install(_CH([_method("docs")]))
    await chunk_writes.insert_chunks([_chunk(embedding_model="older-model")])  # type: ignore[list-item]
    assert ch.writes() == ["loom.chunks"]


async def test_a_move_copies_the_index_rows_first(install: Any) -> None:
    """The copy into a namespace whose method is `hnsw` writes the index rows of the
    copied chunks first, inside ClickHouse, under the key the copy gives them."""
    ch = install(_CH([_method("dst")]))
    move = dict(revision=3, upto_version=9, to_namespace="dst", to_version=11, to_revision=4)

    assert await chunk_writes.copy_revision("o", "src", "doc://a", **move)

    assert ch.writes() == ["loom.chunk_vectors", "loom.chunks"]
    kind, sql, params, settings = next(c for c in ch.calls if c[0] == "execute")
    assert sql == vector_index_repo.COPY_REVISION
    assert sql.startswith("INSERT INTO loom.chunk_vectors ") and " FROM loom.chunks " in sql
    assert settings["materialize_skip_indexes_on_insert"] == 0
    assert params == {
        "org": "o",
        "ns": "src",
        "uri": "doc://a",
        "rev": 3,
        "v": 9,
        "to_ns": "dst",
        "to_v": 11,
        "model": MODEL,
        "dim": WIDTH,
    }

    # the place it leaves has the method, the place it goes has not: chunks only
    ch = install(_CH([_method("src")]))
    assert await chunk_writes.copy_revision("o", "src", "doc://a", **move)
    assert ch.writes() == ["loom.chunks"]

    # a failed index copy fails the move's copy before any chunk is copied
    ch = install(_CH([_method("dst")], failing="INSERT INTO loom.chunk_vectors"))
    with pytest.raises(BackendUnavailableError, match="could not be written"):
        await chunk_writes.copy_revision("o", "src", "doc://a", **move)
    assert ch.writes() == ["loom.chunk_vectors"]


async def test_a_restore_fills_the_index_rows_before_it_unretires(install: Any) -> None:
    """The restored ingestions' index rows are filled from `loom.chunks` before their
    supersession rows are deleted: between the two the version is not live yet."""
    ch = install(_CH([_method("docs")]))
    at = datetime(2026, 1, 2, 3, 4, 5)

    await chunk_writes.unretire("o", "docs", "doc://a", [5, 6], at)

    assert ch.writes() == ["loom.chunk_vectors", "DELETE"]
    kind, sql, params, settings = next(c for c in ch.calls if c[0] == "execute")
    assert sql == vector_index_repo.FILL_VERSIONS
    assert settings["materialize_skip_indexes_on_insert"] == 0
    assert params == {
        "org": "o",
        "ns": "docs",
        "uri": "doc://a",
        "vs": [5, 6],
        "model": MODEL,
        "dim": WIDTH,
    }
    # only what the index lacks, and no chunk an erasure stamped
    assert "NOT IN (SELECT chunk_idx, doc_version FROM loom.chunk_vectors" in sql
    assert "doc_superseded_at IS NULL" in sql

    # a failed fill leaves the version retired
    ch = install(_CH([_method("docs")], failing="INSERT INTO loom.chunk_vectors"))
    with pytest.raises(BackendUnavailableError, match="could not be written"):
        await chunk_writes.unretire("o", "docs", "doc://a", [5], at)
    assert ch.writes() == ["loom.chunk_vectors"]

    # a namespace without the method: the un-retirement alone
    ch = install(_CH([]))
    await chunk_writes.unretire("o", "docs", "doc://a", [5], at)
    assert ch.writes() == ["DELETE"]


async def test_an_unreadable_state_writes_no_index_row(install: Any) -> None:
    """A state that cannot be read never turns an index on, and is not cached: the
    next write reads it again."""
    ch = install(_CH(RuntimeError("no state")))
    await chunk_writes.insert_chunks([_chunk()])  # type: ignore[list-item]
    assert ch.writes() == ["loom.chunks"]

    ch.state = [_method("docs")]
    await chunk_writes.insert_chunks([_chunk()])  # type: ignore[list-item]
    assert ch.writes() == ["loom.chunks", "loom.chunk_vectors", "loom.chunks"]

    # a client that has not connected is as unreadable
    ch = install(_CH([_method("docs")]))
    ch._client = None  # type: ignore[assignment]
    await chunk_writes.insert_chunks([_chunk()])  # type: ignore[list-item]
    assert ch.writes() == ["loom.chunks"]


async def test_an_index_insert_names_the_batchs_own_org(install: Any) -> None:
    """The state is read for the org of the batch's rows, and another org's `hnsw`
    namespace of the same name turns nothing on."""
    ch = install(_CH([_method("docs")]))
    await chunk_writes.insert_chunks([_chunk(org="other-org")])  # type: ignore[list-item]
    state_read = next(c for c in ch.calls if c[0] == "read")
    assert state_read[2] == {"org": "other-org"}
    assert all(r["org"] == "other-org" for r in ch.rows["loom.chunk_vectors"])


async def test_a_reset_after_an_erasure_is_written_only_where_an_index_is(install: Any) -> None:
    ch = install(_CH([_method("docs")]))
    await chunk_writes.reset_after_erasure("o", "plain")
    assert ch.writes() == []
    await chunk_writes.reset_after_erasure("o", "docs")
    kind, sql, params, _ = next(c for c in ch.calls if c[0] == "execute")
    assert sql == vector_index_repo.WRITE_RESET
    assert params["org"] == "o" and params["ns"] == ["docs"]
    assert params["detail"] == '{"reason": "erasure"}'

    # an unreadable state fails closed: the reset is requested
    ch = install(_CH(RuntimeError("no state")))
    await chunk_writes.reset_after_erasure("o", "plain")
    assert ch.writes() == ["loom.chunk_vector_state"]

    # a request that cannot be written is logged: the write it follows keeps its answer
    ch = install(_CH([_method("docs")], failing="INSERT INTO loom.chunk_vector_state"))
    await chunk_writes.reset_after_erasure("o", "docs")
    assert ch.writes() == ["loom.chunk_vector_state"]

"""The copy row of a chunk goes in before its index row and the chunk, in every statement
that makes a chunk live, once every live replica runs the copy's migration
(`server/knowledge/app/chunk_writes.py`), through a recording client.

A defect these fail on: a chunk written before its copy row, a chunk or an index row
written after its copy statement failed, a copy row written while a replica whose erasure
has no step for the table may serve, a process without a heartbeat of its own (a workers
child) that never writes copy rows, reads the replica list once for each write, answers
from a read older than one heartbeat interval or opens the process's other gates with its
read, a chunk left out of a copy that has started (or once this process saw the gate
open) where the write should refuse, a refusal that wrote part of a batch, a failed copy
whose log names one namespace of its batch, and a copy statement that takes a stub's row
or another pick than the chunk copy's. CH-free; tests/unit/test_vector_copy_rows.py
checks the rows a batch takes.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import numpy as np
import pytest

from server.core import instances
from server.core.errors import BackendUnavailableError
from server.core.schema import vector_index_ddl
from server.core.vectors.index import domain as vi
from server.core.vectors.index import ivf
from server.core.vectors.index import state as index_state
from server.knowledge.app import chunk_writes, ivf_routers
from server.knowledge.domain import vector_copy
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import vector_copy as vector_copy_repo
from server.settings import settings

# Taken at collection, before tests/unit/conftest.py replaces them for each test.
_REAL_COPY_SLOT = chunk_writes._copy_slot
_REAL_REPLICAS_AT_COPY = chunk_writes._replicas_at_copy

MODEL, WIDTH = "fake-ngram-4", 4
COPY = "loom.chunk_ivf"
MOVE = dict(revision=3, upto_version=9, to_namespace="dst", to_version=11, to_revision=4)


class _Embedder:
    model_name, dim = MODEL, WIDTH


class _CH:
    """Records every statement in order; answers the state read with `state`, the read
    of the live replicas with one row at each schema version of `replicas` (or raises
    it), the read of the declared index with one `WIDTH` wide, and fails the statements
    whose text or table holds `failing`."""

    _client = object()  # connected, as the state cache checks

    def __init__(
        self,
        state: list[dict[str, Any]] | Exception = (),
        failing: str = "",
        replicas: Sequence[int] | Exception = (),
    ) -> None:
        self.state, self.failing, self.replicas = state, failing, replicas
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
            return list(self.state)
        if f"FROM {instances.TABLE}" in sql:
            await asyncio.sleep(0)  # in flight while other writes start
            if isinstance(self.replicas, Exception):
                raise self.replicas
            return [
                {"instance_id": str(i), "schema_version": v} for i, v in enumerate(self.replicas)
            ]
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self._record("read", sql, params, None)
        if "system.data_skipping_indices" in sql:
            return {"type_full": vector_index_ddl.index_type(WIDTH)}
        if " AS ids" in sql:
            return {"ids": [5]}  # the postings' ids of the versions a delete names
        if " AS term_rows" in sql:
            return {"term_rows": 0}  # none left after their delete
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
            elif kind == "execute" and text.split()[0] in ("INSERT", "DELETE"):
                out.append(text.split()[2])
        return out

    def replica_reads(self) -> int:
        return sum(f"FROM {instances.TABLE}" in text for _, text, _, _ in self.calls)

    def statements(self, table: str) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
        """The text, parameters and settings of each statement that writes `table`."""
        return [
            (text, params, settings)
            for kind, text, params, settings in self.calls
            if kind == "execute"
            and text.split()[0] in ("INSERT", "DELETE")
            and text.split()[2] == table
        ]


def _method(namespace: str) -> dict[str, Any]:
    return {"namespace": namespace, "slot": "method", "value": vi.HNSW, "detail": "{}"}


def _copy_state(namespace: str, value: str) -> dict[str, Any]:
    return {"namespace": namespace, "slot": "copy/documents", "value": value, "detail": "{}"}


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
        "created_at": datetime(2026, 1, 2, 3, 4, 5),
    }
    return {**row, **over}


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch):
    def _install(ch: _CH) -> _CH:
        index_state.reset_cache()
        monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
        monkeypatch.setattr(chunk_writes, "get_embedder", lambda: _Embedder())
        return ch

    yield _install
    index_state.reset_cache()


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch):
    """`gate(open, slots)`: whether every live replica runs the copy's migration, as the
    heartbeat's last read says, and the copy slot each namespace reads ('' for none, None
    for a state that cannot be read). Returns the migrations the write asked about and
    the namespaces whose slot it read."""

    def _gate(is_open: bool, slots: dict[str, str | None] | None = None):
        asked: list[int] = []
        read: list[str] = []

        def every_live_replica_at(migration: int, live: Any = None) -> bool:
            asked.append(migration)
            return is_open

        async def copy_slot(org: str, namespace: str) -> str | None:
            read.append(namespace)
            return (slots or {}).get(namespace, "")

        monkeypatch.setattr(chunk_writes, "_replicas_at_copy", _REAL_REPLICAS_AT_COPY)
        # a heartbeat read inside the live window: the write reads no replica list itself
        monkeypatch.setattr(instances, "live_rows", lambda: [{"schema_version": 0}])
        monkeypatch.setattr(instances, "every_live_replica_at", every_live_replica_at)
        monkeypatch.setattr(chunk_writes, "_copy_slot", copy_slot)
        return asked, read

    return _gate


@pytest.fixture
def no_heartbeat(monkeypatch: pytest.MonkeyPatch):
    """A process that holds no replica list, as a workers child, which writes no instance
    row and runs no heartbeat loop: the gate is the real one, over the client's rows."""
    monkeypatch.setattr(chunk_writes, "_replicas_at_copy", _REAL_REPLICAS_AT_COPY)
    monkeypatch.setattr(chunk_writes, "_own_read", (-math.inf, []))
    instances._reset_for_tests()
    yield
    instances._reset_for_tests()


async def test_the_copy_rows_go_in_before_the_index_rows_and_the_chunks(
    install: Any, gate: Any
) -> None:
    """With every replica at the migration a batch's copy rows are one committed insert
    ahead of its index rows and its chunks: one row for each chunk that carries a
    vector, a hidden one too, and none for a stub."""
    asked, _ = gate(True)
    ch = install(_CH([_method("docs")]))
    rows = [_chunk(idx=0), _chunk(idx=1, hidden=1), _chunk(idx=2, embedding_dim=0, embedding=[])]

    assert await chunk_writes.insert_chunks(rows) == 3  # type: ignore[arg-type]

    assert ch.writes() == [COPY, "loom.chunk_vectors", "loom.chunks"]
    assert asked == [vector_copy.COPY_MIGRATION]
    assert ch.rows[COPY] == vector_copy.copy_rows(rows)
    assert [(r["chunk_idx"], r["hidden"]) for r in ch.rows[COPY]] == [(0, 0), (1, 1)]
    copy_insert = next(c for c in ch.calls if c[1] == COPY)
    assert copy_insert[3] == {"async_insert": 0, "wait_for_async_insert": 1}
    assert [r["chunk_idx"] for r in ch.rows["loom.chunk_vectors"]] == [0]
    assert chunk_writes._copy_seen_open

    # a batch of stubs alone sends no copy statement
    ch = install(_CH())
    await chunk_writes.insert_chunks([_chunk(embedding_dim=0, embedding=[])])  # type: ignore[list-item]
    assert ch.writes() == ["loom.chunks"]


async def test_a_clustered_namespaces_rows_take_their_cluster_off_the_event_loop(
    install: Any, gate: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row of a namespace with a serving generation takes the cluster its centroids
    assign and the namespace's band, assigned in a thread; any other row, and every
    row of a namespace with none, the fresh tier."""
    gate(True)
    ch = install(_CH([_method("docs")]))
    cents = ivf.Centroids(
        generation=2,
        matrix=np.asarray([[1, 0, 0, 0], [0, 1, 0, 0]], dtype=np.float32),
        ids=np.asarray([5, 9], dtype=np.uint32),
        sizes={5: 1, 9: 1},
        band=80,
    )
    asked: list[tuple[str, str, str]] = []

    async def centroids(org: str, namespace: str, model: str, **_: Any) -> ivf.Centroids | None:
        asked.append((org, namespace, model))
        return cents if namespace == "docs" else None

    threaded: list[Any] = []
    real = asyncio.to_thread

    async def to_thread(fn: Any, *args: Any) -> Any:
        threaded.append(fn)
        return await real(fn, *args)

    monkeypatch.setattr(ivf_routers, "centroids", centroids)
    monkeypatch.setattr(chunk_writes.asyncio, "to_thread", to_thread)
    rows = [
        _chunk(idx=0, embedding=[0.1, 0.9, 0.0, 0.0]),
        _chunk(idx=1, embedding=[0.8, 0.1, 0.1, 0.0]),
        _chunk("other", idx=0),
        _chunk(idx=2, embedding_dim=0, embedding=[]),
    ]

    await chunk_writes.insert_chunks(rows)  # type: ignore[arg-type]

    placed = [(r["namespace"], r["chunk_idx"], r["cid"], r["band"]) for r in ch.rows[COPY]]
    assert placed == [("docs", 0, 9, 80), ("docs", 1, 5, 80), ("other", 0, 0, 0)]
    assert threaded == [ivf.assign_rows]
    assert asked == [("o", "docs", MODEL), ("o", "other", MODEL)]


async def test_a_shadows_chunks_take_no_copy_row(install: Any, gate: Any) -> None:
    """A search scans a derived shadow beside whatever reads its target, so a copy of its
    chunks would be read by nothing: a batch, a move and a tag rewrite into a shadow write
    none, and a shadow's write asks neither the gate nor a copy slot, so a closed gate
    refuses none of them."""
    asked, read = gate(False, {"docs~derived": vi.READY})
    ch = install(_CH())
    move = chunks_repo.RevisionMove("doc://a", revision=3, upto_version=9, to_version=11, tags=[])

    await chunk_writes.insert_chunks([_chunk("docs~derived")])  # type: ignore[list-item]
    shadow = {**MOVE, "to_namespace": "docs~derived"}
    assert await chunk_writes.copy_revision("o", "docs~derived", "doc://a", **shadow)  # type: ignore[arg-type]
    assert await chunk_writes.copy_revisions("o", "docs~derived", [move])

    assert COPY not in ch.writes() and "loom.chunks" in ch.writes()
    assert asked == [] and read == []

    # beside a target's chunk in one batch, only the target's takes its row
    gate(True)
    await chunk_writes.insert_chunks([_chunk(), _chunk("docs~derived", idx=1)])  # type: ignore[list-item]
    assert [(r["namespace"], r["chunk_idx"]) for r in ch.rows[COPY]] == [("docs", 0)]


async def test_a_failed_copy_insert_fails_the_write_before_anything_else(
    install: Any, gate: Any
) -> None:
    gate(True)
    ch = install(_CH([_method("docs")], failing=COPY))
    with pytest.raises(BackendUnavailableError) as refused:
        await chunk_writes.insert_chunks([_chunk()])  # type: ignore[list-item]
    assert refused.value.status_code == 503
    assert str(refused.value) == vector_copy.COPY_NOT_WRITTEN
    assert ch.writes() == [COPY]

    # a move's and a tag rewrite's copy statement fail theirs the same way
    move = chunks_repo.RevisionMove("doc://a", revision=3, upto_version=9, to_version=11, tags=[])
    for write in (
        chunk_writes.copy_revision("o", "src", "doc://a", **MOVE),  # type: ignore[arg-type]
        chunk_writes.copy_revisions("o", "docs", [move]),
    ):
        ch = install(_CH([_method("docs"), _method("dst")], failing="INSERT INTO loom.chunk_ivf"))
        with pytest.raises(BackendUnavailableError, match="vector copy"):
            await write
        assert ch.writes() == [COPY]


async def test_a_failed_copy_of_a_batch_logs_each_of_its_namespaces(
    install: Any, gate: Any, caplog: pytest.LogCaptureFixture
) -> None:
    gate(True)
    install(_CH(failing=COPY))
    with (
        caplog.at_level(logging.WARNING, logger=chunk_writes.__name__),
        pytest.raises(BackendUnavailableError),
    ):
        await chunk_writes.insert_chunks([_chunk("team"), _chunk("docs"), _chunk("team", 1)])  # type: ignore[list-item]
    assert [r.getMessage() for r in caplog.records] == [
        "knowledge write: the vector copy of ['docs', 'team'] was not written: RuntimeError"
    ]


async def test_before_the_gate_opens_a_write_takes_no_copy_row(install: Any, gate: Any) -> None:
    """While a replica below the migration may serve, and no copy has started, every
    write goes on without copy rows, and the process has not seen the gate open."""
    asked, read = gate(False)
    ch = install(_CH())
    move = chunks_repo.RevisionMove("doc://a", revision=3, upto_version=9, to_version=11, tags=[])

    await chunk_writes.insert_chunks([_chunk(), _chunk("other")])  # type: ignore[list-item]
    assert await chunk_writes.copy_revision("o", "src", "doc://a", **MOVE)  # type: ignore[arg-type]
    assert await chunk_writes.copy_revisions("o", "docs", [move])

    assert COPY not in ch.writes() and "loom.chunks" in ch.writes()
    assert asked == [vector_copy.COPY_MIGRATION] * 3
    assert read == ["docs", "other", "dst", "docs"]
    assert not chunk_writes._copy_seen_open


@pytest.mark.parametrize(
    "slots",
    [{"other": "building"}, {"other": "ready"}, {"other": None}],
    ids=["started", "ready", "unreadable"],
)
async def test_a_write_to_a_started_copy_refuses_while_the_gate_is_closed(
    install: Any, gate: Any, slots: dict[str, str | None]
) -> None:
    """A copy that has started is to hold every chunk, and a state that cannot be read
    may say it has: the write refuses with a retryable 503. Every namespace of the batch
    is checked before any statement, so the refusal writes nothing."""
    gate(False, slots)
    ch = install(_CH())
    with pytest.raises(BackendUnavailableError) as refused:
        await chunk_writes.insert_chunks([_chunk(), _chunk("other")])  # type: ignore[list-item]
    assert refused.value.status_code == 503
    assert str(refused.value) == vector_copy.COPY_NOT_WRITTEN
    assert ch.writes() == []

    # a move into such a namespace refuses as well, before its chunks are copied
    with pytest.raises(BackendUnavailableError):
        await chunk_writes.copy_revision("o", "src", "doc://a", **{**MOVE, "to_namespace": "other"})  # type: ignore[arg-type]
    assert ch.writes() == []


async def test_once_the_gate_was_seen_open_a_write_it_cannot_confirm_refuses(
    install: Any, gate: Any
) -> None:
    """A replica below the migration that joins later (a rollback) closes the gate: a
    process that took copy rows before refuses from then on rather than leave a chunk
    out of the copy."""
    gate(True)
    ch = install(_CH())
    await chunk_writes.insert_chunks([_chunk()])  # type: ignore[list-item]
    assert ch.writes() == [COPY, "loom.chunks"]

    _, read = gate(False)
    with pytest.raises(BackendUnavailableError, match="vector copy"):
        await chunk_writes.insert_chunks([_chunk(namespace="fresh")])  # type: ignore[list-item]
    assert ch.writes() == [COPY, "loom.chunks"]
    assert read == []  # the latch decides without a state read


async def test_a_move_copies_its_copy_rows_first(install: Any, gate: Any) -> None:
    """A move's copy statement precedes the chunks'. It reads the chunk rows the chunk
    copy reads, under the target's stamps, and an open gate reads no copy slot."""
    _, read = gate(True, {"src": vi.READY})
    ch = install(_CH())
    assert await chunk_writes.copy_revision("o", "src", "doc://a", **MOVE)  # type: ignore[arg-type]

    assert ch.writes() == [COPY, "loom.chunks"]
    assert read == []
    [(sql, params, settings)] = ch.statements(COPY)
    assert sql == vector_copy_repo.COPY_REVISION
    assert params == {
        "org": "o",
        "ns": "src",
        "uri": "doc://a",
        "rev": 3,
        "v": 9,
        "to_ns": "dst",
        "to_v": 11,
        "rd": 0,
        "ord": 0,
        "wd": 0,
    }
    assert settings == {"async_insert": 0, "wait_for_async_insert": 1}


async def test_a_reflag_copies_with_its_flags(install: Any, gate: Any) -> None:
    """A re-flag in place takes its hidden flag from the flags, which it binds as the
    chunk copy does."""
    gate(True)
    ch = install(_CH())
    flags = chunks_repo.ChunkFlags(
        idx=(0, 1), reason=("", "css_hidden"), passage=("", "p" * 64), hidden=(0, 1)
    )
    copy = {**MOVE, "to_namespace": "docs", "to_revision": 3}
    assert await chunk_writes.copy_revision("o", "docs", "doc://a", **copy, flags=flags)  # type: ignore[arg-type]

    [(sql, params, _)] = ch.statements(COPY)
    assert sql == vector_copy_repo.COPY_REVISION_FLAGGED
    assert params["f_idx"] == [0, 1] and params["f_hidden"] == [0, 1]
    assert ch.writes() == [COPY, "loom.chunks"]


async def test_a_tag_rewrite_copies_its_copy_rows_first(install: Any, gate: Any) -> None:
    moves = [
        chunks_repo.RevisionMove("doc://a", revision=3, upto_version=9, to_version=11, tags=["x"]),
        chunks_repo.RevisionMove("doc://b", revision=1, upto_version=2, to_version=12, tags=[]),
    ]
    gate(True)
    ch = install(_CH())
    assert await chunk_writes.copy_revisions("o", "docs", moves)
    assert ch.writes() == [COPY, "loom.chunks"]
    [(sql, params, _)] = ch.statements(COPY)
    assert sql == vector_copy_repo.COPY_REVISIONS
    assert params["uris"] == ["doc://a", "doc://b"] and params["to_vs"] == [11, 12]
    assert (params["org"], params["ns"]) == ("o", "docs")


def test_the_copy_statements_pick_the_rows_the_chunk_copy_picks() -> None:
    """Each copy statement reads the chunk rows its chunk copy reads, takes only those
    that carry a vector, leaves `part_key` to the table's default and writes `set_id`,
    `cid` and `band` as 0. A re-flag's hidden flag is its flags'."""
    statements = {
        vector_copy_repo.COPY_REVISION: chunks_repo.REVISION_PICK,
        vector_copy_repo.COPY_REVISION_FLAGGED: chunks_repo.REVISION_PICK,
        vector_copy_repo.COPY_REVISIONS: chunks_repo.MOVED_SQL,
    }
    for sql, pick in statements.items():
        columns, selected = sql.split(" SELECT ", 1)
        assert columns.startswith(f"INSERT INTO {COPY} (") and "part_key" not in columns
        assert selected.startswith("org, ") and ", embedding_model, 0, 0, 0, " in selected
        assert "FROM loom.chunks WHERE org = {org:String} AND " in selected
        assert pick in selected
        assert sql.endswith("AND embedding_dim > 0 AND length(embedding) = embedding_dim")
        assert (chunks_repo.FLAGGED_HIDDEN in sql) is (
            sql == vector_copy_repo.COPY_REVISION_FLAGGED
        )


async def test_a_deleted_versions_copy_rows_go_after_its_chunks(install: Any) -> None:
    """`chunks.delete_versions`, every caller's delete of versions, deletes the copy
    rows of the same versions right after the chunk rows and before the postings."""
    ch = install(_CH())
    await chunks_repo.delete_versions("o", "docs", [("doc://a", 7)])
    assert ch.writes() == ["loom.chunks", COPY, "loom.chunk_terms", "loom.chunk_terms"]
    [(sql, params, _)] = ch.statements(COPY)
    [(chunk_sql, _, _)] = ch.statements("loom.chunks")
    assert sql == chunk_sql.replace("loom.chunks", COPY, 1)
    assert params == {"org": "o", "ns": "docs", "rows": [("doc://a", 7)]}


async def test_a_process_without_a_heartbeat_reads_the_replica_list(
    install: Any, no_heartbeat: None
) -> None:
    """A workers child writes no instance row and runs no heartbeat loop: its first write
    reads the replica list itself, and once every live replica runs the copy's migration
    its copy rows go in. That read serves the next write inside one heartbeat interval,
    and no other gate of the process: the process's list stays unread."""
    at = vector_copy.COPY_MIGRATION
    ch = install(_CH(replicas=[at, at + 1]))
    await chunk_writes.insert_chunks([_chunk()])  # type: ignore[list-item]
    await chunk_writes.insert_chunks([_chunk(idx=1)])  # type: ignore[list-item]

    assert ch.writes() == [COPY, "loom.chunks", COPY, "loom.chunks"]
    assert ch.replica_reads() == 1
    assert chunk_writes._copy_seen_open
    assert instances.live_rows() == []
    assert not instances.every_live_replica_at(at)


@pytest.mark.parametrize(
    "replicas",
    [[vector_copy.COPY_MIGRATION, vector_copy.COPY_MIGRATION - 1], [], RuntimeError("no list")],
    ids=["older-replica", "no-replica", "unreadable"],
)
async def test_without_every_replica_at_the_migration_a_child_takes_no_copy_row(
    install: Any, no_heartbeat: None, replicas: list[int] | Exception
) -> None:
    """A replica below the migration, a list with no live row and a read that fails each
    leave the gate closed: the writes go on without copy rows, as no copy has started. One
    read serves both writes: the list it read, or the heartbeat interval a read that found
    no live replica or failed waits before it is sent again."""
    ch = install(_CH(replicas=replicas))
    await chunk_writes.insert_chunks([_chunk()])  # type: ignore[list-item]
    await chunk_writes.insert_chunks([_chunk(idx=1)])  # type: ignore[list-item]
    assert ch.writes() == ["loom.chunks", "loom.chunks"]
    assert ch.replica_reads() == 1
    assert not chunk_writes._copy_seen_open


async def test_writes_that_find_no_replica_list_share_one_read(
    install: Any, no_heartbeat: None
) -> None:
    """Writes that start while the read of the list is in flight wait for it and take its
    answer: one read, and each write takes its copy rows."""
    ch = install(_CH(replicas=[vector_copy.COPY_MIGRATION]))
    await asyncio.gather(
        *(chunk_writes.insert_chunks([_chunk(idx=i)]) for i in range(3))  # type: ignore[list-item]
    )
    assert ch.replica_reads() == 1
    assert sorted(ch.writes()) == sorted([COPY, "loom.chunks"] * 3)


async def test_a_failed_replica_read_is_sent_again_one_heartbeat_interval_later(
    install: Any,
    no_heartbeat: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The writes inside the interval after a failed read send none and log no more; the
    first write after it reads the list again, and takes its copy rows once every
    replica is at the migration."""
    ch = install(_CH(replicas=RuntimeError("no list")))
    with caplog.at_level(logging.WARNING, logger=chunk_writes.__name__):
        for idx in range(3):
            await chunk_writes.insert_chunks([_chunk(idx=idx)])  # type: ignore[list-item]
    assert ch.replica_reads() == 1
    assert [r.getMessage() for r in caplog.records] == [
        "knowledge write: the replica list was not read: RuntimeError"
    ]

    ch.replicas = [vector_copy.COPY_MIGRATION]
    started, rows = chunk_writes._own_read
    monkeypatch.setattr(
        chunk_writes, "_own_read", (started - settings.instance_heartbeat_seconds, rows)
    )
    await chunk_writes.insert_chunks([_chunk(idx=3)])  # type: ignore[list-item]
    assert ch.replica_reads() == 2
    assert ch.writes()[-2:] == [COPY, "loom.chunks"]


async def test_a_replica_list_read_one_heartbeat_interval_ago_is_read_again(
    install: Any, no_heartbeat: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read that found live rows answers for one heartbeat interval, as a heartbeat read
    does, not for the live window: the first write after it reads the list again. The gate
    opens then once no replica is below the migration, and a write refuses then once one
    below it serves again."""
    at = vector_copy.COPY_MIGRATION
    ch = install(_CH(replicas=[at, at - 1]))

    def one_interval_later() -> None:
        ended, rows = chunk_writes._own_read
        monkeypatch.setattr(
            chunk_writes, "_own_read", (ended - settings.instance_heartbeat_seconds, rows)
        )

    await chunk_writes.insert_chunks([_chunk()])  # type: ignore[list-item]
    ch.replicas = [at, at]
    await chunk_writes.insert_chunks([_chunk(idx=1)])  # type: ignore[list-item]
    one_interval_later()
    await chunk_writes.insert_chunks([_chunk(idx=2)])  # type: ignore[list-item]
    assert ch.replica_reads() == 2
    assert ch.writes() == ["loom.chunks", "loom.chunks", COPY, "loom.chunks"]

    ch.replicas = [at, at - 1]
    one_interval_later()
    with pytest.raises(BackendUnavailableError, match="vector copy"):
        await chunk_writes.insert_chunks([_chunk(idx=3)])  # type: ignore[list-item]
    assert ch.replica_reads() == 3
    assert len(ch.writes()) == 4


async def test_the_copy_slot_is_read_from_the_namespace_state(install: Any) -> None:
    """The slot is the namespace's `copy/documents` row: its value, '' with no row, and
    None when the state cannot be read."""
    install(_CH([_copy_state("docs", "ready"), _copy_state("other-ns", "building")]))
    assert await _REAL_COPY_SLOT("o", "docs") == "ready"
    assert await _REAL_COPY_SLOT("o", "plain") == ""

    install(_CH(RuntimeError("no state")))
    assert await _REAL_COPY_SLOT("o", "docs") is None

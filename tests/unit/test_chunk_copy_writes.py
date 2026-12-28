"""The copy row of a chunk goes in before its index row and the chunk, in every statement
that makes a chunk live (`server/knowledge/app/chunk_writes.py`), through a recording
client; and once every replica stores no chunk vector, a chunk of a namespace whose vector
is in the copy is written without it.

A defect these fail on: a chunk written before its copy row, a chunk or an index row
written after its copy statement failed, a failed copy whose log names one namespace of its
batch, a copy statement that takes a stub's row or another pick than the chunk copy's, a
chunk stored without its vector before every replica runs the build that reads none, a
mirror's or a shadow's chunk stored without its vector, a shadow's chunk with no copy
row or one outside its label set once every replica copies them, one with a copy row
while an older replica may serve, a copy out of a shadow that reads its vectors from the
shadow's copy, which may lack them, a write that empties the vectors of its caller's
rows, and a mirror's copy row written before its access set's row or in a set other than
its document's list's, by a text write's own rows. CH-free;
tests/unit/test_vector_copy_rows.py checks the rows a batch takes.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import numpy as np
import pytest

from server.core import set_ids
from server.core.errors import BackendUnavailableError
from server.core.schema import vector_index_ddl
from server.core.vectors.index import access_sets, ivf
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.app import chunk_writes, ivf_routers, mirror_access_sets, writes
from server.knowledge.domain import access_list, vector_copy
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import vector_copy as vector_copy_repo
from server.knowledge.store import vector_index as vector_index_repo

# Each test's chunk writes insert their copy rows on the client it installs.
pytestmark = pytest.mark.copy_rows

# Taken at collection, before tests/unit/conftest.py replaces them for each test.
_REAL_VECTORS_DROPPED = chunk_writes.vectors_dropped
_REAL_SHADOW_COPIED = chunk_writes.shadow_copied

MODEL, WIDTH = "fake-ngram-4", 4
COPY = "loom.chunk_ivf"
# The statements that copy chunk rows into the document graph table.
INDEX = vector_index_repo.COPIES[DOCUMENT_INDEX.index_table]
MOVE = dict(revision=3, upto_version=9, to_namespace="dst", to_version=11, to_revision=4)


class _Embedder:
    model_name, dim = MODEL, WIDTH


class _CH:
    """Records every statement in order; answers the state read with `state`, the read
    of the declared index with one `WIDTH` wide, and fails the statements whose text or
    table holds `failing`."""

    _client = object()  # connected, as the state cache checks

    def __init__(self, state: Sequence[dict[str, Any]] | Exception = (), failing: str = "") -> None:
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
            return list(self.state)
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


def _built(namespace: str) -> list[dict[str, Any]]:
    """The state of an `hnsw` namespace whose build has begun, so its writes take index
    rows (`domain.copy_tables`)."""
    return [_method(namespace), {**_method(namespace), "slot": "build", "value": vi.READY}]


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
def shadows_copied(monkeypatch: pytest.MonkeyPatch):
    """`shadows_copied(open)`: whether every replica of every deployment runs the build
    that copies a derived shadow's chunks."""

    def _copied(is_open: bool) -> None:
        async def answer() -> bool:
            return is_open

        monkeypatch.setattr(chunk_writes, "shadow_copied", answer)

    return _copied


@pytest.fixture
def dropped(monkeypatch: pytest.MonkeyPatch):
    """`dropped(open)`: whether every replica of every deployment stores no chunk vector."""

    def _dropped(is_open: bool) -> None:
        async def answer() -> bool:
            return is_open

        monkeypatch.setattr(chunk_writes, "vectors_dropped", answer)

    return _dropped


async def test_the_copy_rows_go_in_before_the_index_rows_and_the_chunks(install: Any) -> None:
    """A batch's copy rows are one committed insert ahead of its index rows and its
    chunks: one row for each chunk that carries a vector, a hidden one too, and none for a
    stub."""
    ch = install(_CH(_built("docs")))
    rows = [_chunk(idx=0), _chunk(idx=1, hidden=1), _chunk(idx=2, embedding_dim=0, embedding=[])]

    assert await chunk_writes.insert_chunks(rows) == 3  # type: ignore[arg-type]

    assert ch.writes() == [COPY, "loom.chunk_vectors", "loom.chunks"]
    assert ch.rows[COPY] == vector_copy.copy_rows(rows)
    assert [(r["chunk_idx"], r["hidden"]) for r in ch.rows[COPY]] == [(0, 0), (1, 1)]
    copy_insert = next(c for c in ch.calls if c[1] == COPY)
    assert copy_insert[3] == {"async_insert": 0, "wait_for_async_insert": 1}
    assert [r["chunk_idx"] for r in ch.rows["loom.chunk_vectors"]] == [0]

    # a batch of stubs alone sends no copy statement
    ch = install(_CH())
    await chunk_writes.insert_chunks([_chunk(embedding_dim=0, embedding=[])])  # type: ignore[list-item]
    assert ch.writes() == ["loom.chunks"]


async def test_a_clustered_namespaces_rows_take_their_cluster_off_the_event_loop(
    install: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row of a namespace with a serving generation takes the cluster its centroids
    assign and the namespace's band, assigned in a thread; any other row, and every
    row of a namespace with none, the fresh tier."""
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


async def test_a_shadows_chunks_take_copy_rows_in_their_label_sets(
    install: Any, shadows_copied: Any
) -> None:
    """A search reads a filled derived shadow from the copy by the reader's label sets, so
    once every replica runs the build that copies them, a batch, a move and a tag rewrite
    into a shadow write its copy rows, a batch's each in its chunk's label set, a
    target's beside it in set 0."""
    shadows_copied(True)
    ch = install(_CH())
    move = chunks_repo.RevisionMove("doc://a", revision=3, upto_version=9, to_version=11, tags=[])

    await chunk_writes.insert_chunks([_chunk("docs~derived", label_set_id=41)])  # type: ignore[list-item]
    shadow = {**MOVE, "to_namespace": "docs~derived"}
    assert await chunk_writes.copy_revision("o", "docs~derived", "doc://a", **shadow)  # type: ignore[arg-type]
    assert await chunk_writes.copy_revisions("o", "docs~derived", [move])

    assert ch.writes().count(COPY) == 3
    assert [(r["namespace"], r["set_id"]) for r in ch.rows[COPY]] == [("docs~derived", 41)]

    await chunk_writes.insert_chunks([_chunk(), _chunk("docs~derived", idx=1, label_set_id=42)])  # type: ignore[list-item]
    assert [(r["namespace"], r["chunk_idx"], r["set_id"]) for r in ch.rows[COPY][1:]] == [
        ("docs", 0, 0),
        ("docs~derived", 1, 42),
    ]


async def test_a_copy_out_of_a_shadow_takes_each_vector_from_its_chunk(
    install: Any, shadows_copied: Any
) -> None:
    """A shadow's copy holds a chunk only once a write or the fill copied it, and its
    chunks keep their vectors, so every copy out of a shadow takes them from its chunks:
    a declassified document's move to its target, whose method is `hnsw`, writes its copy
    rows and index rows from them, as do a re-flag and a tag rewrite in the shadow. A copy
    out of any other namespace reads its copy."""
    shadows_copied(True)
    ch = install(_CH(_built("docs")))
    shadow = "docs~derived"
    target = {**MOVE, "to_namespace": "docs"}
    assert await chunk_writes.copy_revision("o", shadow, "doc://a", **target, labels=(0, []))  # type: ignore[arg-type]
    [(sql, params, _)] = ch.statements(COPY)
    assert sql == vector_copy_repo.COPY_REVISION_RELABELLED_FROM_SHADOW
    assert (params["ns"], params["to_ns"], params["l_set"]) == (shadow, "docs", 0)
    [(index_sql, index_params, _)] = ch.statements("loom.chunk_vectors")
    assert index_sql == INDEX.revision_from_shadow
    assert (index_params["ns"], index_params["to_ns"]) == (shadow, "docs")

    flags = chunks_repo.ChunkFlags(idx=(0,), reason=("",), passage=("",), hidden=(0,))
    move = chunks_repo.RevisionMove("doc://a", revision=3, upto_version=9, to_version=11, tags=[])
    in_place = {**MOVE, "to_namespace": shadow}
    ch = install(_CH())
    assert await chunk_writes.copy_revision("o", shadow, "doc://a", **in_place)  # type: ignore[arg-type]
    assert await chunk_writes.copy_revision("o", shadow, "doc://a", **in_place, flags=flags)  # type: ignore[arg-type]
    assert await chunk_writes.copy_revisions("o", shadow, [move])
    assert [sql for sql, _, _ in ch.statements(COPY)] == [
        vector_copy_repo.COPY_REVISION_FROM_SHADOW,
        vector_copy_repo.COPY_REVISION_FLAGGED_FROM_SHADOW,
        vector_copy_repo.COPY_REVISIONS_FROM_SHADOW,
    ]

    ch = install(_CH(_built("docs")))
    assert await chunk_writes.copy_revision("o", "src", "doc://a", **target, labels=(0, []))  # type: ignore[arg-type]
    assert [sql for sql, _, _ in ch.statements(COPY)] == [vector_copy_repo.COPY_REVISION_RELABELLED]
    [(index_sql, _, _)] = ch.statements("loom.chunk_vectors")
    assert index_sql == INDEX.revision


async def test_a_shadows_chunks_take_no_copy_row_while_an_older_replica_serves(
    install: Any, shadows_copied: Any
) -> None:
    """A replica of the build before ranks a shadow's copy rows beside its chunks, so
    while one may serve, a batch, a move and a tag rewrite into a shadow write none, and
    the shadow's fill copies them later; a target's chunk beside one in a batch takes its
    row."""
    shadows_copied(False)
    ch = install(_CH())
    move = chunks_repo.RevisionMove("doc://a", revision=3, upto_version=9, to_version=11, tags=[])

    await chunk_writes.insert_chunks([_chunk("docs~derived", label_set_id=41)])  # type: ignore[list-item]
    shadow = {**MOVE, "to_namespace": "docs~derived"}
    assert await chunk_writes.copy_revision("o", "docs~derived", "doc://a", **shadow)  # type: ignore[arg-type]
    assert await chunk_writes.copy_revisions("o", "docs~derived", [move])
    assert COPY not in ch.writes() and "loom.chunks" in ch.writes()

    await chunk_writes.insert_chunks([_chunk(), _chunk("docs~derived", idx=1)])  # type: ignore[list-item]
    assert [(r["namespace"], r["chunk_idx"]) for r in ch.rows[COPY]] == [("docs", 0)]


MIRROR = "acl-0123456789abcdef01234567"


def _mirrored(
    access: access_list.AccessList,
) -> tuple[documents_repo.DocumentInsertRow, list[chunks_repo.ChunkInsertRow]]:
    """A text write's document row in the mirror under `access`, and its chunk rows, as
    the write builds them."""
    doc = documents_repo.build_document_row(
        prior=None,
        org="o",
        namespace=MIRROR,
        source_uri="drive:plan#src-1",
        content="text",
        version=7,
        access_json=access_list.to_json(access),
    )
    chunks = chunks_repo.build_chunk_rows(
        org="o",
        namespace=MIRROR,
        source_uri="drive:plan#src-1",
        title="",
        chunks=[Chunk(idx=0, text="text")],
        contexts=[""],
        embeddings=[[0.5] * WIDTH],
        tags=[],
        metadata="{}",
        doc_version=7,
        revision=1,
        doc_format="",
        embedding_model=MODEL,
        embedding_dim=WIDTH,
        now=datetime(2026, 1, 2, 3, 4, 5),
        author={"agent": "-", "user_id": "-", "session_id": "-", "source_class": ""},
        head=doc,
    )
    return doc, chunks


@pytest.mark.parametrize("kept", [True, False])
async def test_a_mirror_writes_its_set_row_then_copy_rows_in_its_lists_set(
    install: Any, monkeypatch: pytest.MonkeyPatch, kept: bool
) -> None:
    """A text write's own document and chunk rows: the list the document stores names its
    copy rows' set, whose row goes in first; before the sets are kept, set 0 and no set
    row."""

    async def is_kept() -> bool:
        return kept

    monkeypatch.setattr(mirror_access_sets, "kept", is_kept)
    ch = install(_CH())
    access = access_list.AccessList(emails=("ana@example.com",), owner="ana@example.com")
    doc, chunks = _mirrored(access)

    await chunk_writes.insert_chunks(chunks, lists=writes._lists([doc]))

    keys = access_list.access_keys(access)
    set_id = set_ids.set_id(keys) if kept else 0
    assert [r["set_id"] for r in ch.rows[COPY]] == [set_id]
    if kept:
        assert ch.writes()[:2] == [access_sets.TABLE, COPY]
        hashes = access_sets.key_hashes(keys)
        assert ch.rows[access_sets.TABLE] == [
            {"org": "o", "namespace": MIRROR, "set_id": set_id, "key_hashes": hashes, "rows": 0}
        ]
    else:
        assert ch.writes()[0] == COPY and access_sets.TABLE not in ch.writes()


async def test_the_shadow_gate_reads_the_fleet_through_its_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every write of a shadow's chunks asks the fleet's cache again, at the migration of
    the build that copies them, so a replica of an older build that comes back closes it
    at the next period; a fleet that cannot be read raises."""
    answers: list[bool | None] = [True, False, None]
    asked: list[int] = []

    async def fleet_state_cached(migration: int) -> bool | None:
        asked.append(migration)
        return answers.pop(0)

    monkeypatch.setattr(chunk_writes.instances, "fleet_state_cached", fleet_state_cached)
    assert [await _REAL_SHADOW_COPIED() for _ in range(2)] == [True, False]
    with pytest.raises(RuntimeError):
        await _REAL_SHADOW_COPIED()
    assert asked == [vector_copy.SHADOW_COPY_MIGRATION] * 3


async def test_a_shadow_write_while_the_fleet_is_unread_stores_nothing(
    install: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shadow's chunk written with no copy row while its copy says filled would be
    missing from every search of the copy, and only a beat of an older replica makes the
    fill walk it again: while the fleet cannot be read, a batch, a move and a tag rewrite
    into a shadow answer the copy's retryable 503 before anything is stored, and a write
    of no shadow asks nothing."""

    async def unread(migration: int) -> bool | None:
        return None

    monkeypatch.setattr(chunk_writes, "shadow_copied", _REAL_SHADOW_COPIED)
    monkeypatch.setattr(chunk_writes.instances, "fleet_state_cached", unread)
    move = chunks_repo.RevisionMove("doc://a", revision=3, upto_version=9, to_version=11, tags=[])
    shadow = {**MOVE, "to_namespace": "docs~derived"}
    for write in (
        chunk_writes.insert_chunks([_chunk(), _chunk("docs~derived", idx=1)]),  # type: ignore[list-item]
        chunk_writes.copy_revision("o", "docs~derived", "doc://a", **shadow),  # type: ignore[arg-type]
        chunk_writes.copy_revisions("o", "docs~derived", [move]),
    ):
        ch = install(_CH())
        with pytest.raises(BackendUnavailableError) as refused:
            await write
        assert refused.value.status_code == 503
        assert str(refused.value) == vector_copy.COPY_NOT_WRITTEN
        assert ch.writes() == []

    ch = install(_CH())
    await chunk_writes.insert_chunks([_chunk()])  # type: ignore[list-item]
    assert ch.writes() == [COPY, "loom.chunks"]


async def test_a_failed_copy_insert_fails_the_write_before_anything_else(install: Any) -> None:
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
    install: Any, caplog: pytest.LogCaptureFixture
) -> None:
    install(_CH(failing=COPY))
    with (
        caplog.at_level(logging.WARNING, logger=chunk_writes.__name__),
        pytest.raises(BackendUnavailableError),
    ):
        await chunk_writes.insert_chunks([_chunk("team"), _chunk("docs"), _chunk("team", 1)])  # type: ignore[list-item]
    assert [r.getMessage() for r in caplog.records] == [
        "knowledge write: the vector copy of ['docs', 'team'] was not written: RuntimeError"
    ]


async def test_a_move_copies_its_copy_rows_first(install: Any) -> None:
    """A move's copy statement precedes the chunks'. It reads the chunk rows the chunk
    copy reads, under the target's stamps and the chunk copies' time, so a copy row
    expires with its chunk."""
    ch = install(_CH())
    assert await chunk_writes.copy_revision("o", "src", "doc://a", **MOVE)  # type: ignore[arg-type]

    assert ch.writes() == [COPY, "loom.chunks"]
    [(sql, params, settings)] = ch.statements(COPY)
    [(_, chunk_params, _)] = ch.statements("loom.chunks")
    assert sql == vector_copy_repo.COPY_REVISION
    assert params == {
        "org": "o",
        "ns": "src",
        "uri": "doc://a",
        "rev": 3,
        "v": 9,
        "to_ns": "dst",
        "to_v": 11,
        "created_at": chunk_params["created_at"],
        "rd": 0,
        "ord": 0,
        "wd": 0,
    }
    assert isinstance(params["created_at"], datetime)
    assert settings == {"async_insert": 0, "wait_for_async_insert": 1}


async def test_a_reflag_copies_with_its_flags(install: Any) -> None:
    """A re-flag in place takes its hidden flag from the flags, which it binds as the
    chunk copy does."""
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


async def test_a_relabel_copies_with_its_label(install: Any) -> None:
    """A declassify's relabel in place writes its copy rows with the label it binds, as
    the chunk copy writes its chunks, and binds the copy's parameters with it."""
    ch = install(_CH())
    copy = {**MOVE, "to_namespace": "docs", "to_revision": 3}
    labels = (7, ["legal#0:public"])
    assert await chunk_writes.copy_revision("o", "docs", "doc://a", **copy, labels=labels)  # type: ignore[arg-type]

    [(sql, params, _)] = ch.statements(COPY)
    assert sql == vector_copy_repo.COPY_REVISION_RELABELLED
    assert (params["l_set"], params["l_removed"]) == (7, ["legal#0:public"])
    assert (params["to_ns"], params["to_v"]) == ("docs", 11)
    [(chunk_sql, chunk_params, _)] = ch.statements("loom.chunks")
    assert "{l_set:UInt64} AS label_set_id" in chunk_sql and chunk_params["l_set"] == 7
    assert ch.writes() == [COPY, "loom.chunks"]


async def test_a_tag_rewrite_copies_its_copy_rows_first(install: Any) -> None:
    moves = [
        chunks_repo.RevisionMove("doc://a", revision=3, upto_version=9, to_version=11, tags=["x"]),
        chunks_repo.RevisionMove("doc://b", revision=1, upto_version=2, to_version=12, tags=[]),
    ]
    ch = install(_CH())
    assert await chunk_writes.copy_revisions("o", "docs", moves)
    assert ch.writes() == [COPY, "loom.chunks"]
    [(sql, params, _)] = ch.statements(COPY)
    assert sql == vector_copy_repo.COPY_REVISIONS
    assert params["uris"] == ["doc://a", "doc://b"] and params["to_vs"] == [11, 12]
    assert (params["org"], params["ns"]) == ("o", "docs")
    [(_, chunk_params, _)] = ch.statements("loom.chunks")
    assert params["created_at"] == chunk_params["created_at"]


def test_the_copy_statements_pick_the_rows_the_chunk_copy_picks() -> None:
    """Each copy statement reads the chunk rows its chunk copy reads that carry a vector,
    takes their vectors from their copy rows at their own key and width, leaves
    `part_key` to the table's default and writes `cid` and `band` as 0. A copy within
    its namespace keeps its row's access set (`set_id`) and one into another takes set
    0, but one into a derived shadow, which takes the label set it writes
    (`vi.copy_set_id_sql`). A re-flag's hidden flag is its flags', and a relabel's label
    columns are the label it binds."""
    statements = {
        vector_copy_repo.COPY_REVISION: chunks_repo.REVISION_PICK,
        vector_copy_repo.COPY_REVISION_FLAGGED: chunks_repo.REVISION_PICK,
        vector_copy_repo.COPY_REVISION_RELABELLED: chunks_repo.REVISION_PICK,
        vector_copy_repo.COPY_REVISIONS: chunks_repo.MOVED_SQL,
    }
    for sql, pick in statements.items():
        columns, selected = sql.split(" SELECT ", 1)
        assert columns.startswith(f"INSERT INTO {COPY} (") and "part_key" not in columns
        label = "{l_set:UInt64}" if sql == vector_copy_repo.COPY_REVISION_RELABELLED else ""
        if sql == vector_copy_repo.COPY_REVISIONS:
            set_id = vi.copy_set_id_sql("{ns:String}", label="k.label_set_id", other="c.set_id")
        else:
            kept = "if({to_ns:String} = {ns:String}, c.set_id, 0)"
            set_id = vi.copy_set_id_sql(
                "{to_ns:String}", label=label or "k.label_set_id", other=kept
            )
        assert selected.startswith("k.org, ")
        assert f", k.embedding_model, {set_id}, 0, 0, " in selected
        assert ", c.embedding, " in selected and "FROM loom.chunk_ivf AS c INNER JOIN" in sql
        assert "FROM loom.chunks WHERE org = {org:String} AND " in sql
        assert pick in sql and "AND embedding_dim > 0" in sql
        assert "c.doc_version = k.doc_version" in sql
        assert "length(c.embedding) = k.embedding_dim" in sql
        assert (chunks_repo.FLAGGED_HIDDEN in sql) is (
            sql == vector_copy_repo.COPY_REVISION_FLAGGED
        )
        assert ("{l_set:UInt64}, {l_removed:Array(String)}" in sql) is (
            sql == vector_copy_repo.COPY_REVISION_RELABELLED
        )


def test_the_copy_statements_out_of_a_shadow_read_each_chunks_own_vector() -> None:
    """Each copy out of a derived shadow reads the chunk rows its copy out of another
    namespace reads, each with its own whole vector and digest, one row a key, and reads
    no copy row. Into the shadow a row takes the label set it writes, and into another
    namespace set 0."""
    statements = {
        vector_copy_repo.COPY_REVISION_FROM_SHADOW: vector_copy_repo.COPY_REVISION,
        vector_copy_repo.COPY_REVISION_FLAGGED_FROM_SHADOW: vector_copy_repo.COPY_REVISION_FLAGGED,
        vector_copy_repo.COPY_REVISION_RELABELLED_FROM_SHADOW: (
            vector_copy_repo.COPY_REVISION_RELABELLED
        ),
        vector_copy_repo.COPY_REVISIONS_FROM_SHADOW: vector_copy_repo.COPY_REVISIONS,
    }
    for sql, keyed in statements.items():
        columns, selected = sql.split(" SELECT ", 1)
        assert columns == keyed.split(" SELECT ", 1)[0]
        target = "{ns:String}" if keyed == vector_copy_repo.COPY_REVISIONS else "{to_ns:String}"
        label = "{l_set:UInt64}" if "{l_set:UInt64}" in keyed else "k.label_set_id"
        set_id = vi.copy_set_id_sql(target, label=label, other="0")
        assert f", k.embedding_model, {set_id}, 0, 0, " in selected
        assert ", k.embed_input_sha256, k.embedding, " in selected
        assert "loom.chunk_ivf AS c" not in sql and "c." not in selected.split(" FROM ")[0]
        pick = keyed.split(" INNER JOIN (", 1)[1].split(") AS k ON ", 1)[0]
        assert (
            pick.replace(", reach_removed, ", ", reach_removed, embed_input_sha256, embedding, ")
            in sql
        )
        assert sql.endswith(
            ") AS k WHERE length(k.embedding) = k.embedding_dim "
            "LIMIT 1 BY k.source_uri, k.chunk_idx, k.doc_version"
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


async def test_a_chunk_of_a_namespace_whose_vector_is_in_the_copy_is_written_without_it(
    install: Any, dropped: Any, shadows_copied: Any
) -> None:
    """Once every replica stores no chunk vector, a chunk whose namespace drops it is
    written with an empty vector beside its width; an access mirror's and a derived
    shadow's keep theirs, as does a stub. The copy and index rows hold the vector, and the
    caller's rows keep theirs for a retry."""
    dropped(True)
    shadows_copied(True)
    ch = install(_CH(_built("docs")))
    mirror = "acl-" + "0" * 24
    rows = [
        _chunk(idx=0),
        _chunk(mirror, idx=1),
        _chunk("docs~derived", idx=2),
        _chunk(idx=3, embedding_dim=0, embedding=[]),
    ]

    await chunk_writes.insert_chunks(rows)  # type: ignore[arg-type]

    stored = {(r["namespace"], r["chunk_idx"]): r for r in ch.rows["loom.chunks"]}
    assert stored[("docs", 0)]["embedding"] == [] and stored[("docs", 0)]["embedding_dim"] == WIDTH
    assert stored[(mirror, 1)]["embedding"] == [0.5] * WIDTH
    assert stored[("docs~derived", 2)]["embedding"] == [0.5] * WIDTH
    assert stored[("docs", 3)]["embedding"] == []
    assert [r["embedding"] for r in ch.rows[COPY]] == [[0.5] * WIDTH] * 3
    assert [r["chunk_idx"] for r in ch.rows["loom.chunk_vectors"]] == [0]
    assert rows[0]["embedding"] == [0.5] * WIDTH


async def test_before_every_replica_stores_none_a_chunk_keeps_its_vector(
    install: Any, dropped: Any
) -> None:
    dropped(False)
    ch = install(_CH())
    await chunk_writes.insert_chunks([_chunk()])  # type: ignore[list-item]
    assert ch.rows["loom.chunks"][0]["embedding"] == [0.5] * WIDTH


async def test_a_copy_of_chunks_leaves_their_vectors_out_once_every_replica_stores_none(
    install: Any, dropped: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A move, a re-flag and a tag rewrite into a namespace whose vector is in the copy
    write their chunks without it once every replica stores none, and keep it before, or
    into a mirror or a shadow."""
    seen: list[tuple[str, bool]] = []

    async def copy_revision(org: str, namespace: str, uri: str, **kw: Any) -> bool:
        seen.append((kw["to_namespace"], kw["drop_vector"]))
        return True

    async def copy_revisions(org: str, namespace: str, moves: Any, **kw: Any) -> bool:
        seen.append((namespace, kw["drop_vector"]))
        return True

    monkeypatch.setattr(chunks_repo, "copy_revision", copy_revision)
    monkeypatch.setattr(chunks_repo, "copy_revisions", copy_revisions)
    install(_CH())
    move = chunks_repo.RevisionMove("doc://a", revision=3, upto_version=9, to_version=11, tags=[])
    mirror = "acl-" + "0" * 24
    for is_open in (True, False):
        dropped(is_open)
        for to in ("dst", mirror, "dst~derived"):
            await chunk_writes.copy_revision("o", "src", "doc://a", **{**MOVE, "to_namespace": to})  # type: ignore[arg-type]
        await chunk_writes.copy_revisions("o", "docs", [move])

    assert seen == [
        ("dst", True),
        (mirror, False),
        ("dst~derived", False),
        ("docs", True),
        ("dst", False),
        (mirror, False),
        ("dst~derived", False),
        ("docs", False),
    ]


async def test_the_gate_reads_the_fleet_through_its_cache_at_every_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every write asks the fleet's cache again, so a replica of an older build that comes
    back after the gate opened closes it at the next period."""
    answers = [False, True, False]
    asked: list[int] = []

    async def fleet_at_cached(migration: int) -> bool:
        asked.append(migration)
        return answers.pop(0)

    monkeypatch.setattr(chunk_writes.instances, "fleet_at_cached", fleet_at_cached)
    assert [await _REAL_VECTORS_DROPPED() for _ in range(3)] == [False, True, False]
    assert asked == [vector_copy.VECTORS_IN_COPY_MIGRATION] * 3

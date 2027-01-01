"""A namespace's vector index holds no hidden chunk (`server/knowledge/store/vector_index.py`,
`server/knowledge/app/chunk_writes.py`), and a search that reads hidden chunks scans.

The candidate read of an index filters nothing after the graph: a hidden chunk in it
would take a candidate slot that a default search then drops, and a page of hidden
neighbours would come back short. So no hidden chunk is in the index, and the index is
whole when it holds every visible live chunk.

A defect these fail on: a write that gives a hidden chunk an index row, a copy, fill or
build statement that copies one, a completeness count that counts hidden chunks the
index never holds, and a request for hidden chunks sent to an index. CH-free.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.app import chunk_writes, vector_index_read
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_index as vector_index_repo
from tests.unit.test_vector_index_writes import _CH, MODEL, WIDTH, _chunk, _Embedder, _index


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> Any:
    index_state.reset_cache()
    client = _CH(_index("docs"))
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr(chunk_writes, "get_embedder", lambda: _Embedder())
    yield client
    index_state.reset_cache()


async def test_a_hidden_chunk_is_written_with_no_index_row(ch: _CH) -> None:
    """The visible chunk gets its index row; the hidden one is written to
    `loom.chunks` with its marks and to the index not at all."""
    rows = [
        _chunk(idx=0),
        _chunk(idx=1, hidden_reason="low_contrast", hidden_passage=1, hidden=1),
    ]

    assert await chunk_writes.insert_chunks(rows) == 2  # type: ignore[arg-type]

    assert [r["chunk_idx"] for r in ch.rows["loom.chunk_vectors"]] == [0]
    assert ch.rows["loom.chunks"] == rows


async def test_a_write_of_only_hidden_chunks_inserts_no_index_row(ch: _CH) -> None:
    rows = [_chunk(idx=0, hidden_reason="vanish", hidden_passage=0, hidden=1)]

    assert await chunk_writes.insert_chunks(rows) == 1  # type: ignore[arg-type]

    assert ch.writes() == ["loom.chunks"]


def _chunk_reads() -> dict[str, str]:
    """Every statement that reads chunks for the index, by a name of its own: of each
    graph table the copy of a revision, out of a derived shadow too, and the fills of
    retired versions, of each graph table and the staging table the build's count of
    missing rows and its fill, plain and in a namespace whose rows expire, the recall
    check's exact neighbours and the completeness count."""
    out = {
        "EXACT_NEIGHBOURS_STAGING": vector_index_repo.EXACT_NEIGHBOURS_STAGING,
        "LIVE_CHUNKS": vector_index_repo.LIVE_CHUNKS,
    }
    for table in DOCUMENT_INDEX.tables:
        copies = vector_index_repo.COPIES[table]
        out[f"{table} revision"] = copies.revision
        out[f"{table} revision_from_shadow"] = copies.revision_from_shadow
        out[f"{table} fill_versions"] = copies.fill_versions
        out[f"{table} fill_versions_unexpired"] = copies.fill_versions_unexpired
    for table in (*DOCUMENT_INDEX.tables, DOCUMENT_INDEX.staging_table):
        for days in (0, 30):
            reads = vector_index_repo.WALK_READS.of(table, days)
            out[f"{table} missing {days}"] = reads.missing
            out[f"{table} fill {days}"] = reads.fill
    return out


@pytest.mark.parametrize("statement", sorted(_chunk_reads()))
def test_every_statement_that_reads_chunks_for_the_index_leaves_hidden_ones_out(
    statement: str,
) -> None:
    """The copy of a revision, the fill of retired versions, the build's count and fill,
    the recall check's exact neighbours and the completeness count all read visible
    chunks only, so the index and its count agree."""
    assert "hidden = 0" in _chunk_reads()[statement]


def test_a_request_for_hidden_chunks_reads_no_index() -> None:
    q = HybridSearchQuery(
        org="acme",
        namespaces=("docs",),
        embedding_model=MODEL,
        query_vec=[0.5] * WIDTH,
        top_k=10,
        include_hidden=True,
    )
    assert vector_index_read._request_reason(q) == vi.SKIP_FILTERED
    assert vector_index_read._request_reason(dataclasses.replace(q, include_hidden=False)) == ""

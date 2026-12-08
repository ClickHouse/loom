"""A namespace whose document vector search method is `hnsw` gets an index row with
every chunk a write, a move or a restore makes live: after each op the live keys of
`loom.chunks` and the keys of `loom.chunk_vectors` are the same set, with the same
identity columns and the same vectors.

A defect these fail on: a chunk written with no index row, an index row with another
key, author or vector than its chunk, an index part written with its graph, a move or
a restore that leaves the index short or holds a key twice, and an index row written
for a namespace with no method.

The method row is written straight into `loom.chunk_vector_state`, before the first
call that names the org: the server reads an org's state once and keeps it for its
cache period.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("idx-writes")
# The namespaces whose method is `hnsw`; any other namespace of the org has no method.
INDEXED = ("idx-add", "idx-bulk", "idx-move", "idx-restore", "idx-refill")

_SET_METHOD = (
    "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value, actor, written_at) "
    "SELECT {org:String}, arrayJoin({ns:Array(String)}), 'method', 'hnsw', 'test', now64(3)"
)
_KEY = "embedding_model, source_uri, chunk_idx, doc_version, agent, user_id, session_id"
_RETIRED = (
    "(org, namespace, embedding_model, source_uri, doc_version) IN ("
    "SELECT org, namespace, embedding_model, source_uri, doc_version "
    "FROM loom.chunk_supersessions WHERE org = {org:String} AND namespace = {ns:String})"
)
_SCOPE = "org = {org:String} AND namespace = {ns:String}"
_LIVE_CHUNKS = (
    f"SELECT {_KEY} FROM loom.chunks WHERE {_SCOPE} "
    f"AND doc_superseded_at IS NULL AND NOT {_RETIRED} ORDER BY {_KEY}"
)
_INDEX_ROWS = (
    f"SELECT {_KEY} FROM loom.chunk_vectors WHERE {_SCOPE} AND NOT {_RETIRED} ORDER BY {_KEY}"
)
# Index rows whose vector is not the vector of the chunk with the same key.
_OTHER_VECTORS = (
    "SELECT count() FROM loom.chunk_vectors AS v INNER JOIN loom.chunks AS c "
    "ON c.org = v.org AND c.namespace = v.namespace AND c.embedding_model = v.embedding_model "
    "AND c.source_uri = v.source_uri AND c.chunk_idx = v.chunk_idx "
    "AND c.doc_version = v.doc_version "
    "WHERE v.org = {org:String} AND v.namespace = {ns:String} "
    "AND L2Distance(v.embedding, c.embedding) > 0.001"
)
_NEW_PARTS = (
    "SELECT name, secondary_indices_compressed_bytes FROM system.parts "
    "WHERE database = currentDatabase() AND table = 'chunk_vectors' AND active AND level = 0 "
    "AND partition_id IN (SELECT DISTINCT _partition_id FROM loom.chunk_vectors "
    f"WHERE {_SCOPE})"
)
_PARTITIONS = f"SELECT DISTINCT _partition_id FROM loom.chunk_vectors WHERE {_SCOPE}"

TEXT = "Drain a stalled ingest lane.\n\n" + "Replay the dead-letter queue, then the lane. " * 60


@pytest.fixture(scope="module", autouse=True)
def _methods(ch_client_module: Any) -> None:
    ch_client_module.command(_SET_METHOD, parameters={"org": ORG, "ns": list(INDEXED)})


@pytest.fixture(scope="module")
def ch_client_module() -> Any:
    from tests.integration._resources import ch_client_from_env, ch_target_configured

    if not ch_target_configured():
        pytest.skip("Set LOOM_CH_HOST to the ClickHouse the server under test writes to.")
    client = ch_client_from_env(settings={"async_insert": 0, "wait_for_async_insert": 1})
    try:
        yield client
    finally:
        client.close()


def _rows(ch_client: Any, sql: str, ns: str) -> list[tuple[Any, ...]]:
    return [tuple(r) for r in ch_client.query(sql, parameters={"org": ORG, "ns": ns}).result_rows]


def _same_keys_in_both_tables(ch_client: Any, ns: str) -> list[tuple[Any, ...]]:
    """The live keys of the namespace, which both tables hold alike, once each."""
    chunks = _rows(ch_client, _LIVE_CHUNKS, ns)
    assert chunks, "the op wrote no live chunk"
    assert _rows(ch_client, _INDEX_ROWS, ns) == chunks
    assert len(set(chunks)) == len(chunks)  # a key is in the index once
    assert _rows(ch_client, _OTHER_VECTORS, ns) == [(0,)]
    return chunks


def _doc(ns: str, uri: str, **over: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": ns,
        "source_uri": uri,
        "content": TEXT,
        "title": "Stalled lane",
        "agent": "writer",
        "session_id": "s-1",
        **over,
    }


def _uri(label: str) -> str:
    return f"doc://{label}-{uuid.uuid4().hex[:6]}.md"


@pytest.mark.asyncio
async def test_an_add_writes_an_index_row_for_each_chunk(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns, uri = "idx-add", _uri("add")
    async with Agent(org=ORG, namespace=ns, agent="writer", base_url=control_plane_url) as a:
        out = await a.transport.post("/v1/knowledge.add", _doc(ns, uri))
    keys = _same_keys_in_both_tables(ch_client, ns)
    assert len(keys) == out["chunks_created"] > 1
    # the identity columns are the chunk's own
    assert {(k[4], k[6]) for k in keys} == {("writer", "s-1")}
    # the insert left the graph to a merge: its part holds no index bytes
    parts = _rows(ch_client, _NEW_PARTS, ns)
    assert parts and all(int(size) == 0 for _, size in parts), parts


@pytest.mark.asyncio
async def test_a_bulk_add_writes_an_index_row_for_each_chunk(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns = "idx-bulk"
    entries = [
        {"source_uri": _uri(f"bulk-{i}"), "content": f"{i}. {TEXT}", "title": f"Lane {i}"}
        for i in range(3)
    ]
    async with Agent(org=ORG, namespace=ns, agent="writer", base_url=control_plane_url) as a:
        out = await a.transport.post(
            "/v1/knowledge.bulk_add",
            {"org": ORG, "namespace": ns, "agent": "writer", "entries": entries},
        )
    keys = _same_keys_in_both_tables(ch_client, ns)
    assert {k[1] for k in keys} == {e["source_uri"] for e in entries}
    assert len(keys) == sum(w["chunks_created"] for w in out["written"])


@pytest.mark.asyncio
async def test_a_namespace_without_the_method_gets_no_index_row(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns, uri = f"plain-{uuid.uuid4().hex[:6]}", _uri("plain")
    async with Agent(org=ORG, namespace=ns, agent="writer", base_url=control_plane_url) as a:
        await a.transport.post("/v1/knowledge.add", _doc(ns, uri))
    assert _rows(ch_client, _LIVE_CHUNKS, ns)
    assert _rows(ch_client, f"SELECT count() FROM loom.chunk_vectors WHERE {_SCOPE}", ns) == [(0,)]


@pytest.mark.asyncio
async def test_a_move_into_the_namespace_copies_the_index_rows(
    control_plane_url: str, ch_client: Any
) -> None:
    """The document comes from a namespace with no method, so every index row where it
    goes is the move's own."""
    from loom import Agent

    src, dst, uri = f"plain-{uuid.uuid4().hex[:6]}", "idx-move", _uri("move")
    async with Agent(org=ORG, namespace=src, agent="writer", base_url=control_plane_url) as a:
        await a.transport.post("/v1/knowledge.add", _doc(src, uri))
        before = _rows(ch_client, _LIVE_CHUNKS, src)
        out = await a.transport.post(
            "/v1/knowledge.move",
            {"org": ORG, "namespace": src, "to_namespace": dst, "source_uris": [uri]},
        )
    assert out["results"] == [{"source_uri": uri, "moved": True, "reason": ""}]
    keys = _same_keys_in_both_tables(ch_client, dst)
    # the same chunks by the same author, under the version the move gave them
    assert [(k[1], k[2], *k[4:]) for k in keys] == [(k[1], k[2], *k[4:]) for k in before]
    assert _rows(ch_client, _LIVE_CHUNKS, src) == []


@pytest.mark.asyncio
async def test_a_restore_keeps_each_key_in_the_index_once(
    control_plane_url: str, ch_client: Any
) -> None:
    """A delete writes nothing to the index, so the restored version's rows are still
    there: the restore's fill adds none."""
    from loom import Agent

    ns, uri = "idx-restore", _uri("restore")
    async with Agent(org=ORG, namespace=ns, agent="writer", base_url=control_plane_url) as a:
        await a.transport.post("/v1/knowledge.add", _doc(ns, uri))
        written = _same_keys_in_both_tables(ch_client, ns)
        await a.knowledge.delete(uri)
        assert _rows(ch_client, _LIVE_CHUNKS, ns) == []
        assert _rows(ch_client, _INDEX_ROWS, ns) == []  # flagged retired, not removed
        assert (await a.knowledge.restore(uri))["restored"] is True
    assert _same_keys_in_both_tables(ch_client, ns) == written


@pytest.mark.asyncio
async def test_a_restore_fills_the_index_rows_the_index_lacks(
    control_plane_url: str, ch_client: Any
) -> None:
    """The index of the namespace is emptied while the document is deleted, as an
    erasure's drop or a rebuild leaves it: the restore fills the version's rows from
    `loom.chunks` before the version is live again."""
    from loom import Agent

    ns, uri = "idx-refill", _uri("refill")
    async with Agent(org=ORG, namespace=ns, agent="writer", base_url=control_plane_url) as a:
        await a.transport.post("/v1/knowledge.add", _doc(ns, uri))
        written = _same_keys_in_both_tables(ch_client, ns)
        await a.knowledge.delete(uri)
        for (partition_id,) in _rows(ch_client, _PARTITIONS, ns):
            ch_client.command(
                "ALTER TABLE loom.chunk_vectors DROP PARTITION ID {id:String}",
                parameters={"id": partition_id},
            )
        assert _rows(ch_client, f"SELECT count() FROM loom.chunk_vectors WHERE {_SCOPE}", ns) == [
            (0,)
        ]
        assert (await a.knowledge.restore(uri))["restored"] is True
    assert _same_keys_in_both_tables(ch_client, ns) == written

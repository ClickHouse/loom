"""The statements of memory's coded copies (`server/memory/store/vector_copy.py`) run on
clickhouse-local against the tables as `schemas/schema.sql` declares them: the back-fill
of each copy from its base table's servable heads, the dead rows of versions a revision
replaced, counted, read by key and deleted, the rewrite's read of the rows outside a
generation's ids, the keys a stopped turn moved already and the delete of moved rows by
their former cluster, and the clustered candidate read.

A defect these fail on: a fill that copies a superseded or tombstoned version, a key
row of another width, or a row the copy holds already; a dead-row count, read or delete
that takes a live row or misses a dead one; a key `key_of` reads differently from a
rewrite's row and from a held row, so a moved row is inserted twice; a delete of moved
rows that takes the rows inserted in their place; and a candidate read that returns a
row of a cluster it did not probe, or a key twice.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.memory.store import index_store
from server.memory.store import vector_copy as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl_less_vector_codec

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS, MODEL, DIM = "acme", "team", "m", 3
# Two writes of a row, naive UTC as ClickHouse reads them back, and their seconds.
OLD, NEW = datetime(2026, 1, 2, 3, 4, 5), datetime(2026, 1, 2, 4, 5, 6)
OLD_S, NEW_S = (int(t.replace(tzinfo=UTC).timestamp()) for t in (OLD, NEW))
SHA = {i: f"{i:x}" * 64 for i in range(4)}
_SPAN = {"model": MODEL}


@pytest.fixture
def ch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    """The base tables and both copies, every statement sent to them."""
    db = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl_less_vector_codec("memory_embeddings"),
        ddl_less_vector_codec("memory_chunks"),
        ddl_less_vector_codec("memory_ivf"),
        ddl_less_vector_codec("memory_chunk_ivf"),
    )
    monkeypatch.setattr(store, "_default_client", lambda: db)
    monkeypatch.setattr(index_store, "_default_client", lambda: db)
    return db


async def _version(ch: KeptCH, key: str, version: int, **over: Any) -> None:
    """A `loom.memory_embeddings` row of the `private` scope with both vectors."""
    row: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "agent": "bot",
        "user_id": "u",
        "session_id": "-",
        "scope": "private",
        "memory_key": key,
        "memory_type": "fact",
        "embedding_model": MODEL,
        "embedding": [1.0, 0.0, 0.0],
        "embedding_dim": DIM,
        "memory_key_embedding": [0.0, 1.0, 0.0],
        "memory_key_embedding_dim": DIM,
        "version": version,
        "created_at": OLD,
    }
    await ch.insert("loom.memory_embeddings", [{**row, **over}])


async def _chunk(ch: KeptCH, index: int, **over: Any) -> None:
    """A `loom.memory_chunks` row of one session with a vector."""
    row: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "agent": "bot",
        "user_id": "u",
        "session_id": "s",
        "chunk_index": index,
        "content_sha256": SHA[index],
        "content": f"chunk {index}",
        "embedding": [float(index == 0), float(index == 1), float(index == 2)],
        "embedding_model": MODEL,
        "embedding_dim": DIM,
        "created_at": OLD,
    }
    await ch.insert("loom.memory_chunks", [{**row, **over}])


async def _filled(copy: store.Copy) -> int:
    """The copy filled from the start of its base table's walk: the rows it lacked."""
    upto, last = await store.batch_end(copy, ORG, NS, **_SPAN, after="", rows=100)
    assert last
    lacking = await store.missing(copy, ORG, NS, **_SPAN, after="", upto=upto)
    await store.fill(copy, ORG, NS, **_SPAN, after="", upto=upto, rows=100)
    assert await store.missing(copy, ORG, NS, **_SPAN, after="", upto=upto) == 0
    return lacking


def _proposed(copy: store.Copy, row: dict[str, Any]) -> tuple[Any, ...]:
    """What a candidate read proposes of a copy row (`candidate_key`): its memory key, or
    its chunk."""
    key = store.key_of(copy, row)
    return key[1:5] if copy is store.FACTS else key[:3]


async def _keys(ch: KeptCH, copy: store.Copy) -> list[tuple[int, tuple[Any, ...]]]:
    """Every row of the copy: its cluster and its key, as `key_of` reads it."""
    rows = await ch.query_all(f"SELECT cid, {copy.key_select} FROM {copy.table}")
    return sorted((int(r["cid"]), store.key_of(copy, r)) for r in rows)


async def test_the_memory_copy_takes_each_servable_head_and_deletes_dead_rows_by_key(
    ch: KeptCH,
) -> None:
    """`k1` revised (version 1 replaced by 2), `k2` of a key vector of another width,
    `k3` deleted: the fill copies both legs of `k1`'s head and the value of `k2`. A row
    of `k1`'s old version is dead until its delete by key."""
    await _version(ch, "k1", 1)
    await _version(ch, "k1", 2)
    await _version(ch, "k2", 1, memory_key_embedding=[0.5, 0.5], memory_key_embedding_dim=2)
    await _version(ch, "k3", 1, tombstoned_at=NEW)

    assert await _filled(store.FACTS) == 3
    held = [(cid, key[4:]) for cid, key in await _keys(ch, store.FACTS)]
    assert held == [(0, ("k1", 2, "key")), (0, ("k1", 2, "value")), (0, ("k2", 1, "value"))]

    replaced = {"org": ORG, "namespace": NS, "embedding_model": MODEL, "scope": "private"}
    replaced |= {"agent": "bot", "user_id": "u", "session_id": "-", "memory_key": "k1"}
    replaced |= {"version": 1, "leg": "value", "embedding": [1.0, 0.0, 0.0], "created_at": OLD}
    await ch.insert(store.COPY_TABLE, [replaced])
    assert await store.counts(store.FACTS, ORG, NS, **_SPAN) == {"n": 4, "dead": 1}
    dead = await store.dead_keys(store.FACTS, ORG, NS, **_SPAN, scope="private")
    assert dead == [("bot", "u", "-", "k1", 1)]
    assert await store.dead_keys(store.FACTS, ORG, NS, **_SPAN, scope="shared") == []
    assert (
        await store.dead_keys(store.FACTS, ORG, NS, **_SPAN, scope="private", after=dead[0]) == []
    )
    await store.delete_dead(store.FACTS, ORG, NS, **_SPAN, scope="private", keys=dead, wait=False)
    assert await store.counts(store.FACTS, ORG, NS, **_SPAN) == {"n": 3, "dead": 0}


async def test_the_chunk_copy_takes_each_live_chunk_and_deletes_dead_rows_by_key(
    ch: KeptCH,
) -> None:
    """Chunk 0 written again later, chunk 3 tombstoned: the fill copies chunk 0's newer
    row and chunks 1 and 2. A row of chunk 0's older write is dead until its delete."""
    for i in range(3):
        await _chunk(ch, i)
    await _chunk(ch, 0, created_at=NEW)
    await _chunk(ch, 3, tombstoned_at=NEW)

    assert await _filled(store.CHUNKS) == 3
    assert [key for _cid, key in await _keys(ch, store.CHUNKS)][0] == ("s", 0, SHA[0], NEW_S)

    older = {"org": ORG, "namespace": NS, "embedding_model": MODEL, "agent": "bot"}
    older |= {"session_id": "s", "chunk_index": 0, "content_sha256": SHA[0]}
    older |= {"embedding": [1.0, 0.0, 0.0], "created_at": OLD}
    await ch.insert(store.CHUNK_COPY_TABLE, [older])
    assert await store.counts(store.CHUNKS, ORG, NS, **_SPAN) == {"n": 4, "dead": 1}
    dead = await store.dead_keys(store.CHUNKS, ORG, NS, **_SPAN, scope="")
    assert dead == [("s", 0, SHA[0], OLD_S)]
    await store.delete_dead(store.CHUNKS, ORG, NS, **_SPAN, scope="", keys=dead, wait=True)
    assert await store.counts(store.CHUNKS, ORG, NS, **_SPAN) == {"n": 3, "dead": 0}


@pytest.mark.parametrize("copy", [store.FACTS, store.CHUNKS], ids=["memory", "chunks"])
async def test_a_rewrite_moves_each_row_once_into_its_cluster(ch: KeptCH, copy: store.Copy) -> None:
    """Three rows in the fresh tier, moved into clusters 1 and 2 two at a time. The first
    batch is inserted and stopped before its delete: the next read returns its former
    rows again, the held read names them, and the delete by former cluster and key takes
    them and none of the rows inserted in their place."""
    if copy is store.FACTS:
        for key in ("k1", "k2", "k3"):
            await _version(ch, key, 1, memory_key_embedding=[], memory_key_embedding_dim=0)
    else:
        for i in range(3):
            await _chunk(ch, i)
    assert await _filled(copy) == 3
    ids = (1, 2)

    first = await store.rewrite_rows(copy, ORG, NS, **_SPAN, dim=DIM, ids=ids, rows=2, ch=ch)
    assert [int(r["cid"]) for r in first] == [0, 0]
    await store.insert_moved(copy, [store.moved_row(copy, r, 1) for r in first], ch=ch)

    rows = await store.rewrite_rows(copy, ORG, NS, **_SPAN, dim=DIM, ids=ids, rows=10, ch=ch)
    keys = [store.key_of(copy, r) for r in rows]
    assert keys[:2] == [store.key_of(copy, r) for r in first] and len(keys) == 3
    held = await store.held_in_range(copy, ORG, NS, **_SPAN, ids=ids, keys=keys, ch=ch)
    assert held == set(keys[:2])
    await store.insert_moved(copy, [store.moved_row(copy, rows[2], 2)], ch=ch)
    moved = [(int(r["cid"]), key) for r, key in zip(rows, keys, strict=True)]
    await store.delete_moved(copy, ORG, NS, **_SPAN, moved=moved, ch=ch)

    assert await store.rewrite_rows(copy, ORG, NS, **_SPAN, dim=DIM, ids=ids, rows=10, ch=ch) == []
    assert await store.cluster_sizes(copy, ORG, NS, **_SPAN, ch=ch) == {1: 2, 2: 1}
    assert sorted(key for _cid, key in await _keys(ch, copy)) == sorted(keys)


@pytest.mark.parametrize("copy", [store.FACTS, store.CHUNKS], ids=["memory", "chunks"])
async def test_a_clustered_read_proposes_each_key_of_the_probed_clusters_once(
    ch: KeptCH, copy: store.Copy
) -> None:
    """Rows in the fresh tier and clusters 1 and 2: a read of the fresh tier and cluster 1
    proposes their keys alone, nearest first, each once with its rows; a read of every
    cluster proposes every key."""
    if copy is store.FACTS:
        await _version(ch, "k1", 1)
        await _version(ch, "k2", 1, embedding=[0.0, 0.0, 1.0], memory_key_embedding=[0.0, 0.0, 1.0])
        await _version(ch, "k3", 1, embedding=[0.6, 0.8, 0.0], memory_key_embedding=[0.6, 0.8, 0.0])
    else:
        for i in range(3):
            await _chunk(ch, i)
    await _filled(copy)
    rows = await store.rewrite_rows(copy, ORG, NS, **_SPAN, dim=DIM, ids=(1, 2), rows=10, ch=ch)
    keys = list(dict.fromkeys(_proposed(copy, r) for r in rows))
    assert len(keys) == 3
    # The first key's rows stay in the fresh tier, the second's go to cluster 1 and the
    # third's to cluster 2.
    placed = {key: cid for cid, key in enumerate(keys)}
    moving = [r for r in rows if placed[_proposed(copy, r)]]
    moved = [store.moved_row(copy, r, placed[_proposed(copy, r)]) for r in moving]
    await store.insert_moved(copy, moved, ch=ch)
    gone = [(0, store.key_of(copy, r)) for r in moving]
    await store.delete_moved(copy, ORG, NS, **_SPAN, moved=gone, ch=ch)

    asked: dict[str, Any] = {"model": MODEL, "vector": [1.0, 0.0, 0.0], "count": 10}
    asked |= {"multiplier": None, "seconds": 5, "scope": "private", "ch": ch}
    probed = await store.candidates(copy, ORG, NS, cids=[0, 1], **asked)
    assert sorted(store.candidate_key(copy, r) for r in probed) == sorted(keys[:2])
    distances = [float(r["distance"]) for r in probed]
    assert distances == sorted(distances)
    every = await store.candidates(copy, ORG, NS, cids=None, **asked)
    assert sorted(store.candidate_key(copy, r) for r in every) == sorted(keys)
    # A memory key's value row and key row are one candidate.
    assert {int(r["n"]) for r in every} == {2 if copy is store.FACTS else 1}

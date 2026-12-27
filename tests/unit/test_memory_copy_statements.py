"""The statements of memory's coded copies (`server/memory/store/vector_copy.py`) run on
clickhouse-local against the tables as `schemas/schema.sql` declares them: the back-fill
of each copy from its base table's servable heads, under a band, the dead rows of
versions a revision replaced, counted, read by key and deleted, the rewrite's read of
the rows outside a generation's ids in a band, the keys a stopped turn moved already and
the delete of moved rows by their former cluster and band, the build's move of the chunk
copy's rows into its band, the clustered candidate read, the sweep's read of the
namespaces after its cursor, and a user erasure's one read of the namespaces both copies
hold. The client hands a FixedString back as bytes, as the server's driver does, and the
process's zone is behind UTC where a chunk key is read.

A defect these fail on: a fill that copies a superseded or tombstoned version, a key row
of another width, or a row the copy holds already; a dead-row count, read or delete that
takes a live row or misses a dead one; a key `key_of` reads differently from a rewrite's
row and from a held row, as for a hash read as bytes or a `created_at` read in the
process's zone, so a moved row is inserted twice, its former row stays, and the move
never ends; a delete of moved rows that takes the rows inserted in their place, a row of
no band moved into the band under its own cluster among them; a row the fill or a move
files outside its band's partitions; a candidate read that returns a row of a cluster it
did not probe, or a key twice; a sweep that reads again the namespaces before its
cursor; and an erasure that misses a copy's namespace of the user, or names one twice.
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from server.core.vectors.index import budget, ivf
from server.core.vectors.index import domain as vi
from server.erasure.store import steps_index_vectors
from server.memory.app import vector_ivf_build as ivf_build
from server.memory.store import copy_writes, index_store
from server.memory.store import vector_copy as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS, MODEL, DIM = "acme", "team", "m", 3
# Two writes of a row, naive UTC as ClickHouse reads them back, and their seconds.
OLD, NEW = datetime(2026, 1, 2, 3, 4, 5), datetime(2026, 1, 2, 4, 5, 6)
OLD_S, NEW_S = (int(t.replace(tzinfo=UTC).timestamp()) for t in (OLD, NEW))
SHA = {i: f"{i:x}" * 64 for i in range(4)}
_SPAN = {"model": MODEL}


class _DriverCH(KeptCH):
    """KeptCH answering the chunk copy's FixedString hash as the server's driver does:
    bytes, padded with NULs to the column's width, and taking bytes in an insert."""

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        rows = await super().query_all(sql, params, **kw)
        for r in rows:
            if isinstance(r.get("content_sha256"), str):
                r["content_sha256"] = r["content_sha256"].encode().ljust(64, b"\0")
        return rows

    async def insert(self, table: str, rows: list[dict[str, Any]], *args: Any, **kw: Any) -> None:
        text = [{k: v.decode() if isinstance(v, bytes) else v for k, v in r.items()} for r in rows]
        await super().insert(table, text, *args, **kw)


@pytest.fixture
def behind_utc() -> Iterator[None]:
    """The process's zone five hours behind UTC, as a host may run, then restored."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TZ", "America/New_York")
        time.tzset()
        yield
    time.tzset()


@pytest.fixture
def ch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    """The base tables and both copies, every statement sent to them."""
    db = _DriverCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl_less_vector_codec("memory_embeddings"),
        ddl_less_vector_codec("memory_chunks"),
        ddl_less_vector_codec("memory_ivf"),
        ddl_less_vector_codec("memory_chunk_ivf"),
    )
    monkeypatch.setattr(store, "_default_client", lambda: db)
    monkeypatch.setattr(index_store, "_default_client", lambda: db)
    monkeypatch.setattr(copy_writes, "_default_client", lambda: db)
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


def _chunk_copy(**over: Any) -> dict[str, Any]:
    """A `loom.memory_chunk_ivf` row of chunk 0 in the fresh tier."""
    row = {"org": ORG, "namespace": NS, "embedding_model": MODEL, "agent": "bot"}
    row |= {"session_id": "s", "chunk_index": 0, "content_sha256": SHA[0]}
    return row | {"embedding": [1.0, 0.0, 0.0], "created_at": OLD, **over}


async def _filled(copy: store.Copy, band: int = 0) -> int:
    """The copy filled from the start of its base table's walk, under `band`: the rows it
    lacked."""
    upto, last = await store.batch_end(copy, ORG, NS, **_SPAN, after="", rows=100)
    assert last
    lacking = await store.missing(copy, ORG, NS, **_SPAN, after="", upto=upto)
    await store.fill(copy, ORG, NS, **_SPAN, after="", upto=upto, rows=100, band=band)
    assert await store.missing(copy, ORG, NS, **_SPAN, after="", upto=upto) == 0
    return lacking


def _proposed(copy: store.Copy, row: dict[str, Any]) -> tuple[Any, ...]:
    """What a candidate read proposes of a copy row (`candidate_key`): its memory key, or
    its chunk."""
    key = copy.key_of(row)
    return key[1:5] if copy is store.FACTS else key[:3]


async def _keys(ch: KeptCH, copy: store.Copy) -> list[tuple[int, tuple[Any, ...]]]:
    """Every row of the copy: its cluster and its key, as `key_of` reads it."""
    rows = await ch.query_all(f"SELECT cid, {copy.key_select} FROM {copy.table}")
    return sorted((int(r["cid"]), copy.key_of(r)) for r in rows)


async def _placed(ch: KeptCH, copy: store.Copy) -> set[tuple[int, int, int]]:
    """Each row's cluster, band and partition."""
    rows = await ch.query_all(f"SELECT cid, band, part_key FROM {copy.table}")
    return {(int(r["cid"]), int(r["band"]), int(r["part_key"])) for r in rows}


async def _versions_or_chunks(ch: KeptCH, copy: store.Copy) -> None:
    """Three base rows the copy takes a row of each, with no key row."""
    if copy is store.FACTS:
        for key in ("k1", "k2", "k3"):
            await _version(ch, key, 1, memory_key_embedding=[], memory_key_embedding_dim=0)
    else:
        for i in range(3):
            await _chunk(ch, i)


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

    await ch.insert(store.CHUNK_COPY_TABLE, [_chunk_copy()])
    assert await store.counts(store.CHUNKS, ORG, NS, **_SPAN) == {"n": 4, "dead": 1}
    dead = await store.dead_keys(store.CHUNKS, ORG, NS, **_SPAN, scope="")
    assert dead == [("s", 0, SHA[0], OLD_S)]
    await store.delete_dead(store.CHUNKS, ORG, NS, **_SPAN, scope="", keys=dead, wait=True)
    assert await store.counts(store.CHUNKS, ORG, NS, **_SPAN) == {"n": 3, "dead": 0}


def test_a_chunk_rows_key_reads_the_drivers_hash_and_time_as_statements_return_them(
    behind_utc: None,
) -> None:
    """A rewrite's row holds the hash as padded bytes and `created_at` as naive UTC; a
    held or dead row holds both as `toString` and `toUInt32` text and seconds."""
    raw = {"session_id": "s", "chunk_index": 0, "created_at": OLD}
    raw["content_sha256"] = SHA[0].encode().ljust(64, b"\0")
    keyed = {"session_id": "s", "chunk_index": 0, "sha": SHA[0], "version": OLD_S}
    assert store.CHUNKS.key_of(raw) == store.CHUNKS.key_of(keyed) == ("s", 0, SHA[0], OLD_S)


@pytest.mark.parametrize("copy", [store.FACTS, store.CHUNKS], ids=["memory", "chunks"])
async def test_a_rewrite_moves_each_row_once_into_its_cluster(
    ch: KeptCH, behind_utc: None, copy: store.Copy
) -> None:
    """Three rows in the fresh tier, moved into clusters 1 and 2 of the band from 64 two at
    a time. The first batch is inserted and stopped before its delete: the next read
    returns its former rows again, the held read names them, and the delete by former
    cluster, band and key takes them and none of the rows inserted in their place. Each
    row then lies in its band's partition of its cluster."""
    await _versions_or_chunks(ch, copy)
    assert await _filled(copy) == 3
    ids, band = (1, 2), 64
    span = {**_SPAN, "ids": ids, "band": band, "ch": ch}

    first = await store.rewrite_rows(copy, ORG, NS, **span, dim=DIM, rows=2)
    assert [int(r["cid"]) for r in first] == [0, 0]
    await store.insert_moved(copy, [store.moved_row(copy, r, 1, band) for r in first], ch=ch)

    rows = await store.rewrite_rows(copy, ORG, NS, **span, dim=DIM, rows=10)
    keys = [copy.key_of(r) for r in rows]
    assert keys[:2] == [copy.key_of(r) for r in first] and len(keys) == 3
    held = await store.held_in_range(copy, ORG, NS, **span, keys=keys)
    assert held == set(keys[:2])
    await store.insert_moved(copy, [store.moved_row(copy, rows[2], 2, band)], ch=ch)
    moved = [(int(r["cid"]), int(r["band"]), key) for r, key in zip(rows, keys, strict=True)]
    await store.delete_moved(copy, ORG, NS, **_SPAN, moved=moved, ch=ch)

    assert await store.rewrite_rows(copy, ORG, NS, **span, dim=DIM, rows=10) == []
    assert await store.cluster_sizes(copy, ORG, NS, **_SPAN, ch=ch) == {1: 2, 2: 1}
    assert sorted(key for _cid, key in await _keys(ch, copy)) == sorted(keys)
    assert await _placed(ch, copy) == {(1, band, band + 1), (2, band, band + 2)}


@pytest.mark.parametrize("copy", [store.FACTS, store.CHUNKS], ids=["memory", "chunks"])
async def test_a_row_of_no_band_in_its_cluster_moves_into_the_band_under_it(
    ch: KeptCH, behind_utc: None, copy: store.Copy
) -> None:
    """Rows filed in cluster 1 of no band, as a copy clustered before it took the band from
    72: the rewrite reads each as a row of no cluster of the band, none is held there,
    and each moved into the band under cluster 1 survives the delete of its former row.
    The back-fill files a head under the band it is given."""
    await _versions_or_chunks(ch, copy)
    await _filled(copy)
    span = {**_SPAN, "ids": (1, 1), "ch": ch}
    fresh = await store.rewrite_rows(copy, ORG, NS, **span, band=0, dim=DIM, rows=10)
    await store.insert_moved(copy, [store.moved_row(copy, r, 1, 0) for r in fresh], ch=ch)
    gone = [(0, 0, copy.key_of(r)) for r in fresh]
    await store.delete_moved(copy, ORG, NS, **_SPAN, moved=gone, ch=ch)
    assert {(cid, band) for cid, band, _part in await _placed(ch, copy)} == {(1, 0)}

    rows = await store.rewrite_rows(copy, ORG, NS, **span, band=72, dim=DIM, rows=10)
    keys = [copy.key_of(r) for r in rows]
    assert len(keys) == 3 and {int(r["cid"]) for r in rows} == {1}
    assert await store.held_in_range(copy, ORG, NS, **span, band=72, keys=keys) == set()
    await store.insert_moved(copy, [store.moved_row(copy, r, 1, 72) for r in rows], ch=ch)
    moved = [(1, 0, key) for key in keys]
    await store.delete_moved(copy, ORG, NS, **_SPAN, moved=moved, ch=ch)
    assert await store.rewrite_rows(copy, ORG, NS, **span, band=72, dim=DIM, rows=10) == []
    assert await _placed(ch, copy) == {(1, 72, 73)}
    assert sorted(key for _cid, key in await _keys(ch, copy)) == sorted(keys)

    await ch.execute(f"TRUNCATE TABLE {copy.table}")
    assert await _filled(copy, band=72) == 3
    assert await _placed(ch, copy) == {(0, 72, 72)}


@dataclasses.dataclass
class _Batches(ivf_build.Pass):
    """A pass whose budget lasts `left` batches: a move that never ends is cut."""

    left: int = 3

    def spent(self) -> bool:
        self.left -= 1
        return self.left < 0


async def test_the_builds_move_takes_each_chunk_row_into_a_cluster_once_and_ends(
    ch: KeptCH, behind_utc: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fresh tier of three chunk rows moved by the build (`move_rows`) into clusters
    1 and 2: its first batch moves every row, and its second finds none left."""
    for i in range(3):
        await _chunk(ch, i)
    await _filled(store.CHUNKS)

    async def stamped(self: Any, value: str) -> bool:
        return True

    monkeypatch.setattr(ivf_build._Turn, "stamp_start", stamped)
    matrix = np.eye(2, DIM, dtype=np.float32)
    cents = ivf.Centroids(1, matrix, np.asarray([1, 2], dtype=np.uint32), {}, 0)
    state = vi.index_state({"org": ORG, "namespace": NS, "method": vi.IVF})
    env = _Batches(
        ivf_build.CHUNKS, model=MODEL, dim=DIM, flights=budget.Flights(), bands={(ORG, NS): 64}
    )
    turn = ivf_build._Turn(state, env)

    assert await ivf_build.move_rows(turn, cents, (1, 2), value=vi.READY) is True
    assert turn.detail["rewritten"] == 3
    sizes = await store.cluster_sizes(store.CHUNKS, ORG, NS, **_SPAN, ch=ch)
    assert set(sizes) <= {1, 2} and sum(sizes.values()) == 3
    assert {(band, part) for _cid, band, part in await _placed(ch, store.CHUNKS)} <= {
        (64, 65),
        (64, 66),
    }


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
    rows = await store.rewrite_rows(
        copy, ORG, NS, **_SPAN, dim=DIM, ids=(1, 2), band=0, rows=10, ch=ch
    )
    keys = list(dict.fromkeys(_proposed(copy, r) for r in rows))
    assert len(keys) == 3
    # The first key's rows stay in the fresh tier, the second's go to cluster 1 and the
    # third's to cluster 2.
    placed = {key: cid for cid, key in enumerate(keys)}
    moving = [r for r in rows if placed[_proposed(copy, r)]]
    moved = [store.moved_row(copy, r, placed[_proposed(copy, r)], 0) for r in moving]
    await store.insert_moved(copy, moved, ch=ch)
    gone = [(0, 0, copy.key_of(r)) for r in moving]
    await store.delete_moved(copy, ORG, NS, **_SPAN, moved=gone, ch=ch)

    asked: dict[str, Any] = {"model": MODEL, "vector": [1.0, 0.0, 0.0], "count": 10}
    asked |= {"multiplier": None, "seconds": 5, "scope": "private", "ch": ch}
    probed = await store.candidates(copy, ORG, NS, cids=[0, 1], **asked)
    assert sorted(copy.candidate_key(r) for r in probed) == sorted(keys[:2])
    distances = [float(r["distance"]) for r in probed]
    assert distances == sorted(distances)
    every = await store.candidates(copy, ORG, NS, cids=None, **asked)
    assert sorted(copy.candidate_key(r) for r in every) == sorted(keys)
    # A memory key's value row and key row are one candidate.
    assert {int(r["n"]) for r in every} == {2 if copy is store.FACTS else 1}


async def test_the_sweeps_read_names_each_namespace_after_its_cursor(ch: KeptCH) -> None:
    rows = [_chunk_copy(org=org, namespace=ns) for org, ns in (("a", "x"), ("a", "y"), ("b", "x"))]
    await ch.insert(store.CHUNK_COPY_TABLE, [*rows, rows[0]])
    every = await store.namespaces(store.CHUNKS, after=store.FIRST_NAMESPACE)
    assert every == [("a", "x"), ("a", "y"), ("b", "x")]
    assert await store.namespaces(store.CHUNKS, after=("a", "x")) == every[1:]
    assert await store.namespaces(store.CHUNKS, after=("b", "x")) == []


async def test_a_user_erasure_reads_the_namespaces_of_both_copies_at_once(ch: KeptCH) -> None:
    """`own` holds the user's rows in both copies, `chunks` in the chunk copy alone, and
    `summary` another user's memory row of a namespace where the user holds a memory."""
    ch.create(ddl("memory"))
    await ch.insert("loom.memory", [{"org": ORG, "namespace": "summary", "user_id": "u"}])
    fact = {"org": ORG, "embedding_model": MODEL, "scope": "private", "agent": "bot"}
    fact |= {"session_id": "-", "memory_key": "k", "version": 1, "created_at": OLD}
    fact |= {"embedding": [1.0, 0.0, 0.0]}
    await ch.insert(
        store.COPY_TABLE,
        [
            {**fact, "namespace": "own", "user_id": "u"},
            {**fact, "namespace": "summary", "user_id": "other"},
            {**fact, "namespace": "unrelated", "user_id": "other"},
        ],
    )
    await ch.insert(
        store.CHUNK_COPY_TABLE,
        [_chunk_copy(namespace="own", user_id="u"), _chunk_copy(namespace="chunks", user_id="u")],
    )
    found = await steps_index_vectors.memory_copy_namespaces_of_user(ORG, "u", ch=ch)
    assert found == ["chunks", "own", "summary"]

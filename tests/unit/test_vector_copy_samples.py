"""The `ivf` build's reads of the coded copy and the centroid table
(`server/knowledge/store/vector_copy.py`, `server/knowledge/store/vector_centroids.py`):
vectors read off a RowBinary response (`server/core/ch_stream.py`), the rewrite's walk
in key order, and the delete of the rows a rewrite moved. Most run their statements on
clickhouse-local against the tables of schemas/schema.sql, and skip without it.

A defect these fail on: a vector whose values land in another row, or past a chunk's
end; a row of another width read as one of the layout's; a sample that holds the floats
of its response as Python objects or keeps more rows than asked; a rewrite batch that
reads the copy from its start; a rewrite that loses a row's set or label columns; a
group of moved rows deleted in more than one statement, cut short of its bound or past
it, or by a delete system.mutations does not name by its namespace's tag; a rewrite
batch's keys held in a cluster already missed, or matched by another set's row or a row
outside the generation's ids; a recall sample that keeps the rows first in key order of
those it picked; a retrain sample that picks every row of a large cluster, or none of a
small one; a generation read back in another order or with another value; and a
delete of the generations below one that deletes the serving one.
"""

from __future__ import annotations

import struct
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from server.core import ch_params, ch_stream
from server.core.vectors.index import ivf
from server.knowledge.domain import vector_copy
from server.knowledge.store import vector_centroids
from server.knowledge.store import vector_copy as copy_repo
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

ORG, NS, MODEL, DIM = "acme", "docs", "m1", 3072
local = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
SETUP = (
    "SET enable_quantized_codec = 1",
    ddl("chunks"),
    ddl("chunk_ivf"),
    ddl("chunk_supersessions"),
    ddl("vector_centroids"),
)


def _vector(seed: int) -> list[float]:
    return [float(v) for v in np.random.default_rng(seed).normal(size=DIM).astype(np.float32)]


def _copy_row(uri: str, *, cid: int = 0, set_id: int = 0, seed: int = 0) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": NS,
        "embedding_model": MODEL,
        "set_id": set_id,
        "cid": cid,
        "band": 0,
        "source_uri": uri,
        "chunk_idx": 0,
        "doc_version": 1,
        "hidden": 0,
        "agent": "writer",
        "user_id": "alice",
        "session_id": "s1",
        "label_set_id": 7,
        "reach_removed": ["ns-b"],
        "embed_input_sha256": "",
        "embedding": _vector(seed),
        "created_at": datetime(2026, 1, 2, 3, 4, 5),
    }


class _Stream:
    """A client whose `raw_stream` hands over `body` in chunks of `cut` bytes."""

    def __init__(self, body: bytes, cut: int) -> None:
        self.body, self.cut = body, cut
        self.sent: list[str] = []

    @asynccontextmanager
    async def raw_stream(
        self, sql: str, params: Any = None, *, settings: Any = None
    ) -> AsyncIterator[AsyncIterator[bytes]]:
        self.sent.append(sql)

        async def chunks() -> AsyncIterator[bytes]:
            for at in range(0, len(self.body), self.cut):
                yield self.body[at : at + self.cut]

        yield chunks()


def _row_binary(rows: list[tuple[int, list[float]]], width: int) -> bytes:
    """`(cid UInt32, v Array(Float32))` rows as RowBinary: the length of a 3-value
    array is one byte, of 300 two."""
    out = bytearray()
    for cid, values in rows:
        out += struct.pack("<I", cid)
        n = len(values)
        out += bytes([n]) if n < 128 else bytes([(n & 0x7F) | 0x80, n >> 7])
        out += struct.pack(f"<{n}f", *values)
    assert len(out) == len(rows) * ch_stream.vector_layout(copy_repo._SAMPLE_ROW, width).itemsize
    return bytes(out)


async def _read(client: Any, width: int) -> np.ndarray:
    layout = ch_stream.vector_layout(copy_repo._SAMPLE_ROW, width)
    blocks = [b async for b in ch_stream.fixed_rows(client, "SELECT 1", {}, layout)]
    return np.concatenate(blocks) if blocks else np.empty(0, dtype=layout)


@pytest.mark.parametrize("width", [3, 300])
@pytest.mark.parametrize("cut", [1, 7, 1_000_000])
async def test_rows_are_read_whole_across_the_responses_chunks(width: int, cut: int) -> None:
    rows = [(c, [float(c * 1000 + i) for i in range(width)]) for c in range(5)]
    stream = _Stream(_row_binary(rows, width), cut)

    got = await _read(stream, width)

    assert got["cid"].tolist() == [0, 1, 2, 3, 4]
    assert got["v"].tolist() == [v for _, v in rows]
    assert stream.sent == ["SELECT 1\nFORMAT RowBinary"]


async def test_a_vector_of_another_width_or_a_cut_row_is_refused() -> None:
    other = _row_binary([(1, [1.0, 2.0])], 2)
    with pytest.raises(ValueError, match="another length"):
        await _read(_Stream(other + other[:6], 3), 3)  # 14 bytes, one row of width 3
    whole = _row_binary([(1, [1.0, 2.0, 3.0])], 3)
    with pytest.raises(ValueError, match="inside a row"):
        await _read(_Stream(whole + whole[:5], 4), 3)
    # a response read whole is refused alike
    layout = ch_stream.vector_layout(copy_repo._SAMPLE_ROW, 3)
    assert ch_stream.records(whole, layout)["v"].tolist() == [[1.0, 2.0, 3.0]]
    with pytest.raises(ValueError, match="another length"):
        ch_stream.records(other + other[:4], layout)  # 17 bytes, one row of width 3
    with pytest.raises(ValueError, match="inside a row"):
        ch_stream.records(whole + whole[:5], layout)


@local
async def test_a_sample_is_read_into_float16_rows_and_their_clusters(tmp_path: Path) -> None:
    kept = KeptCH(tmp_path, *SETUP)
    await kept.insert(
        "loom.chunk_ivf",
        [_copy_row(f"doc://{i}", cid=3 + i % 2, seed=i) for i in range(4)],
    )

    vectors, cids = await copy_repo.sample_vectors(
        ORG, NS, model=MODEL, dim=DIM, rows=10, of=4, seed=1, from_copy=True, ch=kept
    )

    assert vectors.dtype == np.float16 and vectors.shape == (4, DIM)
    # each row is one stored vector, whole and with its own cluster id; the copy keeps
    # a value as BFloat16, about 3 significant digits
    stored = np.array([_vector(i) for i in range(4)])
    nearest = [int(np.abs(stored - row).max(axis=1).argmin()) for row in vectors]
    assert sorted(nearest) == [0, 1, 2, 3]
    assert [3 + i % 2 for i in nearest] == cids.tolist()
    for i, row in zip(nearest, vectors, strict=True):
        assert np.allclose(row, stored[i], rtol=1e-2, atol=1e-3)
    # every cluster of a range, at most `per` rows each
    vectors, cids = await copy_repo.sample_clusters(
        ORG, NS, model=MODEL, dim=DIM, ids=(3, 4), per=1, seed=1, ch=kept
    )
    assert vectors.shape == (2, DIM) and sorted(cids.tolist()) == [3, 4]
    # a width the rows do not hold samples none
    vectors, cids = await copy_repo.sample_vectors(
        ORG, NS, model=MODEL, dim=8, rows=10, of=4, seed=1, from_copy=True, ch=kept
    )
    assert vectors.shape == (0, 8) and cids.tolist() == []


@local
async def test_a_retrain_sample_picks_about_take_rows_of_each_cluster(tmp_path: Path) -> None:
    """Fails when the retrain sample casts every row of a cluster to keep `per` of
    them, or picks by one share of the whole range, which leaves a small cluster with
    none: a cluster of 120 rows yields about `take` of them however large `per` is, and
    one of 2 rows yields both."""
    kept = KeptCH(tmp_path, *SETUP)
    await kept.insert(
        "loom.chunk_ivf",
        [_copy_row(f"doc://{i}", cid=3, seed=0) for i in range(120)]
        + [_copy_row(f"doc://small-{i}", cid=4, seed=0) for i in range(2)],
    )
    params = {"org": ORG, "ns": NS, "model": MODEL, "lo": 3, "hi": 4, "dim": DIM}

    picked = await kept.query_all(
        f"SELECT cid, count() AS n FROM ({copy_repo.SAMPLE_CLUSTERS}) GROUP BY cid ORDER BY cid",
        params={**params, "per": 100, "take": 4, "seed": 1},
    )

    counts = {int(r["cid"]): int(r["n"]) for r in picked}
    assert 0 < counts[3] < 20 and counts[4] == 2


@local
async def test_a_generation_reads_back_in_id_order(tmp_path: Path) -> None:
    kept = KeptCH(tmp_path, *SETUP)
    matrix = ivf.unit_rows(np.random.default_rng(5).normal(size=(3, 16)))
    await vector_centroids.write_generation(
        ORG,
        NS,
        "documents",
        "",
        model=MODEL,
        generation=2,
        ids=[9, 4, 6],
        matrix=matrix,
        rows=[90, 40, 60],
        seed=2,
        ch=kept,
    )

    held = await vector_centroids.read_generation(
        ORG, NS, "documents", "", model=MODEL, generation=2, ch=kept
    )

    assert held is not None
    assert held.ids.tolist() == [4, 6, 9] and held.rows == {4: 40, 6: 60, 9: 90}
    assert np.array_equal(held.matrix, matrix[[1, 2, 0]])
    assert (
        await vector_centroids.read_generation(
            ORG, NS, "documents", "", model=MODEL, generation=3, ch=kept
        )
        is None
    )


@local
async def test_a_rewrite_keeps_a_rows_set_and_label_columns(tmp_path: Path) -> None:
    kept = KeptCH(tmp_path, *SETUP)
    await kept.insert("loom.chunk_ivf", [_copy_row("doc://a", set_id=9)])

    [row] = await copy_repo.rewrite_rows(
        ORG, NS, model=MODEL, ids=(3, 4), after=(0, 0, "", 0, 0), rows=10, ch=kept
    )
    await copy_repo.insert_copy_rows([vector_copy.rewritten(row, 3, 72)], ch=kept)
    await copy_repo.delete_rewritten(ORG, NS, model=MODEL, keys=[(9, 0, "doc://a", 0, 1)], ch=kept)

    assert await kept.query_all(
        "SELECT set_id, cid, band, part_key, label_set_id, reach_removed FROM loom.chunk_ivf"
    ) == [
        {
            "set_id": 9,
            "cid": 3,
            "band": 72,
            "part_key": 75,
            "label_set_id": 7,
            "reach_removed": ["ns-b"],
        }
    ]


@local
async def test_a_rewrites_deletes_are_named_in_system_mutations_by_their_namespaces_tag(
    tmp_path: Path,
) -> None:
    kept = KeptCH(tmp_path, *SETUP)
    await kept.insert("loom.chunk_ivf", [_copy_row("doc://a"), _copy_row("doc://b")])

    await copy_repo.delete_rewritten(ORG, NS, model=MODEL, keys=[(0, 0, "doc://a", 0, 1)], ch=kept)

    tagged = (
        "SELECT is_done FROM system.mutations WHERE database = 'loom' AND table = 'chunk_ivf' "
        "AND position(command, {tag:String}) > 0"
    )
    assert await kept.query_all(tagged, {"tag": copy_repo.rewrite_tag(ORG, NS)}) == [{"is_done": 1}]
    assert await kept.query_all(tagged, {"tag": copy_repo.rewrite_tag(ORG, "other")}) == []
    # applied: none is left unapplied
    assert await copy_repo.rewrites_unapplied(ORG, NS, ch=kept) == 0
    rows = await kept.query_all("SELECT source_uri FROM loom.chunk_ivf")
    assert rows == [{"source_uri": "doc://b"}]


@local
async def test_a_rewrite_batch_reads_from_its_cursor_in_key_order(tmp_path: Path) -> None:
    kept = KeptCH(tmp_path, *SETUP)
    await kept.execute(
        "INSERT INTO loom.chunk_ivf (org, namespace, embedding_model, set_id, cid, source_uri, "
        "chunk_idx, doc_version, embedding) SELECT 'acme', 'docs', 'm1', number % 2, 0, "
        "concat('doc://', leftPad(toString(number), 6, '0')), 0, 1, "
        "arrayWithConstant(3072, toFloat32(0.5)) FROM numbers(20000)"
    )
    after = (0, 0, "doc://010000", 0, 1)
    params = {
        "org": ORG,
        "ns": NS,
        "model": MODEL,
        "lo": 1,
        "hi": 9,
        "s": after[0],
        "c": after[1],
        "u": after[2],
        "i": after[3],
        "v": after[4],
        "n": 256,
    }

    rows = await copy_repo.rewrite_rows(
        ORG, NS, model=MODEL, ids=(1, 9), after=after, rows=256, ch=kept
    )

    keys = [(r["set_id"], r["cid"], r["source_uri"]) for r in rows]
    assert keys == sorted(keys) and len(keys) == 256
    assert keys[0] == (0, 0, "doc://010002") and {k[0] for k in keys} == {0}
    # the read starts at the cursor and stops at its limit, not at the namespace's end
    read = kept.rows_read(copy_repo.REWRITE_ROWS, params, settings=copy_repo.REWRITE_SETTINGS)
    assert read <= 4 * 256


@local
async def test_a_batchs_keys_held_in_a_cluster_already_are_found(tmp_path: Path) -> None:
    """A row a stopped turn moved is held under a cluster of the generation; the same
    key under another set, or in a cluster outside the ids, is no such row."""
    kept = KeptCH(tmp_path, *SETUP)
    await kept.insert(
        "loom.chunk_ivf",
        [
            _copy_row("doc://moved"),
            _copy_row("doc://moved", cid=3),
            _copy_row("doc://fresh"),
            _copy_row("doc://other-set", set_id=9),
            _copy_row("doc://other-set", cid=3),
            _copy_row("doc://old-ids"),
            _copy_row("doc://old-ids", cid=12),
        ],
    )
    batch = [
        (0, 0, "doc://fresh", 0, 1),
        (0, 0, "doc://moved", 0, 1),
        (0, 0, "doc://old-ids", 0, 1),
        (9, 0, "doc://other-set", 0, 1),
    ]

    held = await copy_repo.rewritten_keys(ORG, NS, model=MODEL, ids=(1, 4), keys=batch, ch=kept)

    assert held == {(0, 0, "doc://moved", 0, 1)}
    # a batch whose keys more than one parameter carries
    many = [(0, 0, f"doc://{'x' * 80}/{i:05d}", 0, 1) for i in range(4096)]
    assert not ch_params.fits(many)
    found = await copy_repo.rewritten_keys(
        ORG, NS, model=MODEL, ids=(1, 4), keys=[*many, *batch], ch=kept
    )
    assert found == held
    assert (
        await copy_repo.rewritten_keys(ORG, NS, model=MODEL, ids=(1, 4), keys=[], ch=kept) == set()
    )


@local
async def test_the_generations_below_one_are_deleted_but_the_serving_one(tmp_path: Path) -> None:
    kept = KeptCH(tmp_path, *SETUP)
    for g in (1, 2, 3):
        await vector_centroids.write_generation(
            ORG,
            NS,
            "documents",
            "",
            model=MODEL,
            generation=g,
            ids=[1],
            matrix=ivf.unit_rows(np.ones((1, 4))),
            rows=[1],
            seed=g,
            ch=kept,
        )

    await vector_centroids.delete_generations_below(
        ORG, NS, "documents", "", generation=3, keep=1, ch=kept
    )

    held = await kept.query_all("SELECT generation FROM loom.vector_centroids ORDER BY generation")
    assert held == [{"generation": 1}, {"generation": 3}]


async def test_a_groups_moved_rows_go_in_one_statement() -> None:
    sent: list[tuple[str, dict[str, Any], dict[str, Any], bool]] = []

    class _Client:
        async def execute(
            self,
            sql: str,
            params: dict[str, Any],
            *,
            settings: dict[str, Any],
            form_params: bool = False,
        ) -> None:
            sent.append((sql, params, settings, form_params))

    keys = [(0, 0, f"doc://{'x' * 80}/{i:05d}", 0, 1) for i in range(4096)]
    assert not ch_params.fits(keys)  # more than one parameter carries

    await copy_repo.delete_rewritten(ORG, NS, model=MODEL, keys=keys, ch=_Client())
    await copy_repo.delete_rewritten(ORG, NS, model=MODEL, keys=keys[:1], wait=True, ch=_Client())

    [(sql, params, applied, form), (_, _, waited, _)] = sent
    assert form and sql.startswith("DELETE FROM loom.chunk_ivf WHERE org = {org:String}")
    assert "<keys>" not in sql
    assert applied == {"lightweight_deletes_sync": 0} and waited == {"lightweight_deletes_sync": 2}
    assert "({tag:String} = {tag:String})" in sql
    assert params["tag"] == copy_repo.rewrite_tag(ORG, NS) != copy_repo.rewrite_tag(ORG, "other")
    bound = [k for name, v in params.items() if name.startswith("keys") for k in v]
    assert bound == keys
    assert sum(ch_params.rendered_width(k) for k in keys) <= copy_repo.REWRITE_DELETE_BYTES


def test_moved_rows_are_grouped_full_up_to_a_deletes_bound() -> None:
    """Each group but the last is as many keys as the bound holds; none is past it."""
    keys = [(0, 0, f"doc://{'x' * 80}/{i:06d}", 0, 1) for i in range(12_000)]
    width = ch_params.rendered_width(keys[0])

    groups = copy_repo.rewrite_groups(keys)

    assert [k for g in groups for k in g] == keys and len(groups) > 2
    full = (copy_repo.REWRITE_DELETE_BYTES - 2) // width
    assert [len(g) for g in groups[:-1]] == [full] * (len(groups) - 1)
    assert 0 < len(groups[-1]) <= full
    assert copy_repo.rewrite_groups([]) == []


@local
async def test_a_recall_sample_keeps_the_rows_of_the_smallest_hashes_it_picked(
    tmp_path: Path,
) -> None:
    """Twice as many rows are picked as kept: those kept are spread over the picked
    rows, not the first of them in key order."""
    kept = KeptCH(tmp_path, *SETUP)
    await kept.execute(
        "INSERT INTO loom.chunk_ivf (org, namespace, embedding_model, set_id, cid, source_uri, "
        "chunk_idx, doc_version, embedding) SELECT 'acme', 'docs', 'm1', 0, 0, "
        "concat('doc://', leftPad(toString(number), 6, '0')), 0, 1, "
        "arrayWithConstant(3072, toFloat32(0.5)) FROM numbers(2000)"
    )
    seed, vectors = 7, 30
    picked = [
        r["source_uri"]
        for r in await kept.query_all(
            "SELECT source_uri FROM loom.chunk_ivf WHERE cityHash64(source_uri, chunk_idx, "
            "doc_version, {seed:UInt64}) % 2000 < {take:UInt64} ORDER BY source_uri",
            {"seed": seed, "take": 2 * vectors},
        )
    ]

    sample = await copy_repo.recall_sample(
        ORG, NS, model=MODEL, vectors=vectors, of=2000, seed=seed, ch=kept
    )

    uris = sorted(key[0] for key, _ in sample)
    assert len(uris) == vectors and set(uris) <= set(picked)
    # spread over what was picked: some of the last quarter in key order is kept
    assert uris != picked[:vectors] and uris[-1] >= picked[3 * len(picked) // 4]

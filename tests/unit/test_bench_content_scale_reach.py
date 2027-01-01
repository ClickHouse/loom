"""bench/content_scale_reach.py with no server: the one-pass scorer against fixtures of a
reader's rows, and against the recall check's exact read on clickhouse-local."""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from bench import content_scale_gates as gates
from bench import content_scale_reach as reach
from server.core import ch
from server.knowledge.domain.access_groups import (
    NIL_SOURCE,
    PRINCIPAL_ALL,
    AccessScope,
    BitmapRow,
)
from server.knowledge.domain.content_vectors import int8_of
from tests.unit import clickhouse_local
from tests.unit import test_vector_leg as leg
from tests.unit.clickhouse_local import STREAM_CHUNK_BYTES

ENTRY: Any = SimpleNamespace(org_id=7, ns_id=60, models=("m",))
SCOPE = AccessScope(frozenset({b"r" * 16}), ordinary=frozenset({60}))


def _block(rows: list[tuple[bytes, int, int, np.ndarray]], dims: int) -> np.ndarray:
    """RowBinary rows of (doc_key, content_version, chunk, vector), as `reach_sql` reads."""
    block = np.zeros(len(rows), reach.row_dtype(dims))
    for i, (key, version, chunk, vector) in enumerate(rows):
        iv = int8_of(vector)
        block[i]["key_hi"] = int.from_bytes(key[:8], "big")
        block[i]["key_lo"] = int.from_bytes(key[8:], "big")
        block[i]["version"], block[i]["chunk"], block[i]["scale"] = version, chunk, iv.scale
        block[i]["length"] = np.frombuffer(reach.varint(dims), np.uint8)
        block[i]["vector"] = iv.values
    return block


def _unit(v: np.ndarray) -> np.ndarray:
    return (v / np.linalg.norm(v)).astype(np.float32)


def test_a_planted_corpus_document_counts_once_and_a_set_document_outside_the_qrels_not() -> None:
    dims = 16
    rng = np.random.default_rng(8)
    query = _unit(rng.normal(size=dims))
    near = lambda scale: _unit(query + scale * _unit(rng.normal(size=dims)))  # noqa: E731
    relevant, other, planted, spread = b"r" * 16, b"o" * 16, b"p" * 16, b"s" * 16
    rows = [
        (planted, 1, 0, query),  # a corpus document nearer the query than its relevant one
        (relevant, 1, 0, near(0.3)),
        (other, 1, 0, near(0.05)),  # a set document the qrels do not name
        *((spread, 1, c, near(0.1)) for c in range(3)),  # one corpus document, three rows
        *((bytes([9, i]) * 8, 1, 0, _unit(rng.normal(size=dims))) for i in range(150)),
    ]
    top = reach.Top(query[None, :])
    for at in range(0, len(rows), 17):  # blocks as the rows arrive
        top.add(_block(rows[at : at + 17], dims))

    best = top.best(0)
    counts = reach.counts(best, {relevant: "d-rel", other: "d-other"}, {"d-rel", "d-x"})

    assert best[0] == (planted, 1, 0)
    assert len(best) == reach.ROWS == len(set(best))
    # The top 10 rows: the planted document, the other set document, the spread one's three
    # rows and the relevant one, then four of the far corpus documents.
    assert set(best[:6]) == {
        (planted, 1, 0),
        (other, 1, 0),
        *((spread, 1, c) for c in range(3)),
        (relevant, 1, 0),
    }
    assert counts == {
        "corpus_top10": 6,  # the planted, the spread one counted once, and four far ones
        "corpus_top100": 96,  # 100 rows less the two set documents' and two spread rows
        "relevant_top10": 1,
        "relevant_top100": 1,
        "relevant": 2,
    }
    assert list(counts) == list(gates.REACH_COUNTS)


def test_a_row_read_twice_in_a_block_takes_one_place_of_the_top() -> None:
    dims = 8
    query = _unit(np.arange(1, dims + 1, dtype=np.float32))
    best, second = b"a" * 16, b"b" * 16
    rows = [
        (best, 1, 0, query),
        (best, 1, 0, query),  # the same row again: an insert sent twice
        (second, 1, 0, _unit(query + 0.3)),
        (b"c" * 16, 1, 0, -query),
    ]
    top = reach.Top(query[None, :], k=2)
    top.add(_block(rows, dims))

    assert top.best(0) == [(best, 1, 0), (second, 1, 0)]
    assert top.read == 4


class _Streamed:
    """A search service whose reach read answers `body`, a RowBinary response, in chunks
    cut at odd places."""

    def __init__(self, body: bytes) -> None:
        self.body = body
        self.asked: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    @contextlib.asynccontextmanager
    async def raw_stream(self, sql: str, params: dict[str, Any], *, settings: Any) -> Any:
        self.asked.append((sql, params, {**settings, "bound": ch.statement_timeout_var.get()}))

        async def chunks() -> Any:
            for at in range(0, len(self.body), STREAM_CHUNK_BYTES):
                yield self.body[at : at + STREAM_CHUNK_BYTES]

        yield chunks()


async def test_each_sets_reach_holds_each_querys_counts_and_their_means(monkeypatch) -> None:
    dims = 8
    rng = np.random.default_rng(9)
    first = _unit(rng.normal(size=dims))
    # The set document is the first query's nearest row and the second's farthest.
    vectors = {"first query": first, "second query": -first}
    relevant = b"\x00" * 15 + b"\x01"
    rows = [(relevant, 1, 0, vectors["first query"])]
    rows += [(bytes([7, i % 256, i // 256]) + bytes(13), 1, 0, _unit(rng.normal(size=dims)))
             for i in range(300)]  # fmt: skip
    client = _Streamed(_block(rows, dims).tobytes())
    monkeypatch.setattr(reach, "BLOCK_ROWS", 64)
    queries = {"q1": vectors["first query"].tolist(), "d1": vectors["second query"].tolist()}

    found = await reach.set_reach(
        client, ENTRY, SCOPE, queries, {"q1": frozenset({"d1"}), "d1": frozenset({"d0"})},
        {relevant: "d1"},
    )  # fmt: skip

    assert found["read"] == len(rows) and found["rows"] == reach.ROWS
    assert found["per_query"] == {
        "q1": dict(zip(gates.REACH_COUNTS, (9, 99, 1, 1, 1), strict=True)),
        "d1": dict(zip(gates.REACH_COUNTS, (10, 100, 0, 0, 1), strict=True)),
    }
    assert found["means"] == dict(zip(gates.REACH_COUNTS, (9.5, 99.5, 0.5, 0.5, 1.0), strict=True))
    [(sql, params, sent)] = client.asked
    assert sql.startswith("/* content:answers_reach */") and sql.endswith("FORMAT RowBinary")
    assert (params["org_id"], params["ns_id"], params["model"]) == (7, 60, "m")
    assert sent == {**reach.vector_codes.TRUTH_READ, "bound": reach.READ_S}


async def test_a_row_of_another_width_or_cut_short_is_refused() -> None:
    block = _block([(b"k" * 16, 1, 0, np.ones(9, np.float32))], 9)
    block["length"] = np.frombuffer(reach.varint(8), np.uint8)
    with pytest.raises(ValueError, match="another width"):
        async for _ in reach.readable_rows(_Streamed(block.tobytes()), ENTRY, SCOPE, 9):
            pass
    body = _block([(b"k" * 16, 1, 0, np.ones(8, np.float32))], 8).tobytes()
    with pytest.raises(ValueError, match="end inside a row"):
        async for _ in reach.readable_rows(_Streamed(body[:-1]), ENTRY, SCOPE, 8):
            pass


class _StreamedShard(leg.Shard):
    """A `Shard` whose `raw_stream` answers a statement's output in chunks cut at odd
    places, as the server's does."""

    @contextlib.asynccontextmanager
    async def raw_stream(self, sql: str, params: dict[str, Any], **_: Any) -> Any:
        body = clickhouse_local._raw(f"USE loom; {sql}", params, path=self.path)

        async def chunks() -> Any:
            for at in range(0, len(body), STREAM_CHUNK_BYTES):
                yield body[at : at + STREAM_CHUNK_BYTES]

        yield chunks()


@leg.needs_ch
async def test_the_one_pass_top_100_is_the_recall_checks_exact_top_100(
    monkeypatch, tmp_path
) -> None:
    shard = _StreamedShard(tmp_path)
    rng = np.random.default_rng(10)
    vectors = rng.normal(size=(300, leg.DIM)).astype(np.float32)
    vectors[41] = vectors[40]  # two rows of one score, ranked by key
    leg._codes(shard, vectors[:120], group=1)
    leg._codes(shard, vectors[120:240], first=120, group=2)
    leg._codes(shard, vectors[240:], first=240, group=3)  # a group the reader does not read
    leg._bitmaps(
        shard,
        [
            BitmapRow(leg.ANA, NIL_SOURCE, (1, 2), 240),
            BitmapRow(PRINCIPAL_ALL, NIL_SOURCE, (1, 2, 3), 300),
        ],
    )
    scope = AccessScope(frozenset({leg.ANA}), ordinary=frozenset({leg.NS}))
    entry = SimpleNamespace(org_id=leg.ORG, ns_id=leg.NS, models=("m",))
    queries = np.stack([vectors[40], *rng.normal(size=(3, leg.DIM))]).astype(np.float32)
    monkeypatch.setattr(reach, "BLOCK_ROWS", 50)
    top = reach.Top(queries)

    async for block in reach.readable_rows(shard, entry, scope, leg.DIM):
        top.add(block)

    assert top.read == 240
    for q, query in enumerate(queries):
        sql, params = leg.store.truth_sql(leg.ORG, leg.NS, "m", query, scope, rows=1000, depth=100)
        truth, _ = await leg.store.truth(shard, sql, params, ns_id=leg.NS, threads=2)
        assert top.best(q) == [(key, version, chunk) for (_, key, version, chunk), _ in truth]
    assert top.best(0)[:2] == [(leg._doc(40), 140, 0), (leg._doc(41), 141, 0)]

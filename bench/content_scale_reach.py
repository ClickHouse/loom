"""The distractors' reach in rung H1's answers (`bench/content_scale_answers.py --rung H1`):
each query's exact top `ROWS` rows of what a reader reads, ranked as the recall check ranks
them (`vector_codes.truth_sql`), counted by document (`counts`). The reader's rows are read
once, streamed in RowBinary (`readable_rows`), and scored on the harness's host against every
query of a set (`Top`), rather than one scan of the namespace a query.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence, Set
from statistics import fmean
from typing import Any

import numpy as np

from bench.content_scale_gates import REACH_COUNTS
from server.core import ch, content_directory
from server.knowledge.domain.access_groups import AccessScope
from server.knowledge.store import vector_codes

ROWS, TOP = 100, 10  # each query's rows counted, and the first of them counted apart
BLOCK_ROWS = 16384  # rows scored at once against a set's queries
# The read's bound: one pass over the reader's rows, about 27 GB at rung H1, each block
# scored before the next is read.
READ_S = 6 * 3600.0
# A row's key: its doc_key's 16 bytes as two big-endian halves, so keys sort as their bytes
# do, then its content_version and chunk, as RowBinary lays them out.
KEY_FIELDS = [("key_hi", ">u8"), ("key_lo", ">u8"), ("version", "<u8"), ("chunk", "<u4")]
_KEY = np.dtype(KEY_FIELDS)


def varint(n: int) -> bytes:
    """`n` as RowBinary writes a length: seven bits a byte, low first."""
    out = bytearray()
    while n >= 0x80:
        out.append(n & 0x7F | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def row_dtype(dims: int) -> np.dtype:
    """A `reach_sql` row as RowBinary lays it out: its key, its scale, then its vector's
    length as a varint and its values."""
    length = ("length", "u1", (len(varint(dims)),))
    return np.dtype([*KEY_FIELDS, ("scale", "<f4"), length, ("vector", "i1", (dims,))])


def reach_sql(entry: content_directory.Entry, scope: AccessScope) -> tuple[str, dict[str, Any]]:
    """Every `vectors` row of the namespace's slice whose code row the caller of `scope`
    reads, as `vector_codes.truth_sql` admits a row, in RowBinary."""
    params: dict[str, Any] = {
        "org_id": entry.org_id,
        "ns_id": entry.ns_id,
        "model": entry.models[0],
    }
    [readable] = vector_codes.readable_sql(params, scope, [entry.ns_id])
    slice_ = "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND model = {model:String}"
    sql = (
        "/* content:answers_reach */ SELECT doc_key, content_version, chunk, scale, vector "
        f"FROM vectors {slice_} AND (doc_key, content_version, chunk) IN "
        f"(WITH {readable} SELECT doc_key, content_version, chunk FROM vector_codes {slice_} "
        f"AND {vector_codes.readable_term([entry.ns_id])}) FORMAT RowBinary"
    )
    return sql, params


def _rows(body: bytes, dtype: np.dtype, length: np.ndarray) -> np.ndarray:
    rows = np.frombuffer(body, dtype)
    if not (rows["length"] == length).all():
        raise ValueError("a vector of another width than its model's")
    return rows


async def readable_rows(
    client: ch.ContentShardClient,
    entry: content_directory.Entry,
    scope: AccessScope,
    dims: int,
) -> AsyncIterator[np.ndarray]:
    """The rows `reach_sql` reads, `BLOCK_ROWS` at a time as they arrive, read around the
    search service's cache as the recall check reads, within `READ_S`."""
    sql, params = reach_sql(entry, scope)
    dtype = row_dtype(dims)
    length = np.frombuffer(varint(dims), np.uint8)
    block = dtype.itemsize * BLOCK_ROWS
    pending = bytearray()
    with ch.statement_timeout(READ_S):
        opened = client.raw_stream(sql, params, settings=dict(vector_codes.TRUTH_READ))
        async with opened as stream:
            async for chunk in stream:
                pending += chunk
                while len(pending) >= block:
                    yield _rows(bytes(pending[:block]), dtype, length)
                    del pending[:block]
    if len(pending) % dtype.itemsize:
        raise ValueError("the reader's rows end inside a row")
    if pending:
        yield _rows(bytes(pending), dtype, length)


class Top:
    """Each query's best `k` rows of those added, ranked as `vector_codes.truth_sql` ranks
    them: the int8 values' dot product with the query times the row's scale, equal scores
    by (doc_key, content_version, chunk), each of those once."""

    def __init__(self, queries: np.ndarray, k: int = ROWS) -> None:
        self.queries = np.asarray(queries, np.float32)
        self.k = k
        n = len(self.queries)
        self.keys = [np.empty(0, _KEY) for _ in range(n)]
        self.scores = [np.empty(0, np.float32) for _ in range(n)]
        # Each query's kth best score so far: a row below it cannot enter.
        self.floor = np.full(n, -np.inf, np.float32)
        self.read = 0

    def add(self, block: np.ndarray) -> None:
        self.read += len(block)
        keys = np.empty(len(block), _KEY)
        for f, _ in KEY_FIELDS:
            keys[f] = block[f]
        # `vectors` is a plain MergeTree, so a row inserted twice (a write sent again) stays
        # twice. It counts once, or the block's kth best score below would sit above the
        # true one.
        _, first = np.unique(keys, return_index=True)
        if len(first) < len(block):
            first.sort()
            block, keys = block[first], keys[first]
        scores = (block["vector"].astype(np.float32) @ self.queries.T) * block["scale"][:, None]
        floor = self.floor
        if len(block) > self.k:
            kth = np.partition(scores, len(block) - self.k, axis=0)[len(block) - self.k]
            floor = np.maximum(floor, kth)
        entering = scores >= floor
        for q in np.flatnonzero(entering.any(axis=0)):
            at = np.flatnonzero(entering[:, q])
            self._merge(int(q), keys[at], scores[at, q])

    def _merge(self, q: int, keys: np.ndarray, scores: np.ndarray) -> None:
        keys = np.concatenate([self.keys[q], keys])
        scores = np.concatenate([self.scores[q], scores])
        order = np.lexsort(
            (keys["chunk"], keys["version"], keys["key_lo"], keys["key_hi"], -scores)
        )
        keys, scores = keys[order], scores[order]
        _, first = np.unique(keys, return_index=True)  # a key's best row is its first
        kept = np.sort(first)[: self.k]
        self.keys[q], self.scores[q] = keys[kept], scores[kept]
        if len(kept) == self.k:
            self.floor[q] = self.scores[q][-1]

    def best(self, q: int) -> list[tuple[bytes, int, int]]:
        """Query `q`'s best rows, best first, each as (doc_key, content_version, chunk)."""
        return [(_doc_key(r), int(r["version"]), int(r["chunk"])) for r in self.keys[q]]


def _doc_key(row: np.void) -> bytes:
    return int(row["key_hi"]).to_bytes(8, "big") + int(row["key_lo"]).to_bytes(8, "big")


def counts(
    rows: Sequence[tuple[bytes, int, int]], set_docs: Mapping[bytes, str], relevant: Set[str]
) -> dict[str, int]:
    """One query's reach from its best rows, best first, each counted by its document: the
    corpus documents in the first `TOP` rows and in all of them, the query's relevant
    documents in each, and how many relevant documents it has. A set document is its set's
    (`set_docs`, by key) and counts only when relevant."""

    def counted(part: Sequence[tuple[bytes, int, int]]) -> tuple[int, int]:
        others = {key for key, _, _ in part if key not in set_docs}
        found = {set_docs[key] for key, _, _ in part if key in set_docs} & relevant
        return len(others), len(found)

    c10, r10 = counted(rows[:TOP])
    c100, r100 = counted(rows)
    return dict(zip(REACH_COUNTS, (c10, c100, r10, r100, len(relevant)), strict=True))


async def set_reach(
    client: ch.ContentShardClient,
    entry: content_directory.Entry,
    scope: AccessScope,
    queries: Mapping[str, Sequence[float]],
    relevant: Mapping[str, Set[str]],
    set_docs: Mapping[bytes, str],
) -> dict[str, Any]:
    """How far the distractors reach each query of a set, by its id with its vector
    (`queries`): its exact top `ROWS` rows of those the caller of `scope` reads, one read of
    them scored against every query (`Top`), counted by document with the query's
    `relevant` documents and the set's documents by key (`counts`), with each count's mean
    over the queries."""
    qids = list(queries)
    top = Top(np.asarray([queries[q] for q in qids], np.float32))
    async for block in readable_rows(client, entry, scope, top.queries.shape[1]):
        top.add(block)
    per_query = {q: counts(top.best(i), set_docs, relevant[q]) for i, q in enumerate(qids)}
    means = {k: fmean(c[k] for c in per_query.values()) for k in REACH_COUNTS}
    return {"rows": ROWS, "read": top.read, "means": means, "per_query": per_query}

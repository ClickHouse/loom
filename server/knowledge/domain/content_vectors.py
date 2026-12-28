"""A content namespace's vector of record and its sign code, and the query words the
vector leg scores them with (docs/architecture/content-shards.md#vectors-of-record,
design §2.3, §3.6, §4.3). Pure: no I/O.

A vector of record is the int8 form of the content model's vector (`int8_of`): its values
and one float32 scale, the largest magnitude over 127, so `values * scale` is the vector
to within half a step. Its sign code (`sign_code`) has one bit a dimension, set where the
int8 value is above 0, in 64-bit words: bit `j` of word `w` is dimension `64 * w + j`,
sixteen words at 1,024 dimensions, as `vector_codes.code` holds them. A query is scored
against the codes at signed 4-bit levels (`query_levels`) by six bit counts
(`code_score`), and its best candidates are rescored by their int8 vectors (`dot`). The
width comes from the vector: nothing here assumes 1,024.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

# The int8 range a vector of record uses: symmetric, so -128 is never stored.
INT8_LEVELS = 127
# The magnitude levels of a query's 4-bit form: -7..7, three magnitude bits and a sign.
QUERY_LEVELS = 7
QUERY_BITS = 3
_WORD_BITS = 64
# The set bits of each byte value, to count a word's bits a byte at a time.
_BYTE_BITS = np.array([bin(b).count("1") for b in range(256)], dtype=np.int64)


@dataclass(frozen=True)
class Int8Vector:
    """A vector of record: its int8 values and its float32 scale."""

    values: np.ndarray  # int8, one per dimension
    scale: float


@dataclass(frozen=True)
class QueryWords:
    """A query at signed 4-bit levels (`levels`, -7..7), and for each magnitude bit `j`
    the words of the dimensions whose level is positive (`pos[j]`) or negative (`neg[j]`)
    and has bit `j` of its magnitude set, in `sign_code`'s word layout."""

    levels: np.ndarray  # int8, one per dimension
    pos: tuple[tuple[int, ...], ...]
    neg: tuple[tuple[int, ...], ...]


def int8_of(vec: Sequence[float] | np.ndarray) -> Int8Vector:
    """`vec` as a vector of record: a symmetric per-vector scale, the largest magnitude
    over 127, as float32, and each coordinate over it rounded to the nearest integer. A
    zero vector keeps scale 0 and zero values."""
    x = np.asarray(vec, dtype=np.float32)
    scale = np.float32(np.abs(x).max(initial=0.0) / INT8_LEVELS)
    if scale == 0:
        return Int8Vector(np.zeros(x.shape, dtype=np.int8), 0.0)
    values = np.clip(np.rint(x / scale), -INT8_LEVELS, INT8_LEVELS).astype(np.int8)
    return Int8Vector(values, float(scale))


def dot(query: Sequence[float] | np.ndarray, values: np.ndarray, scales: np.ndarray) -> np.ndarray:
    """The dot product of `query` with each vector of record, the int8 rows of `values`
    (one a row) times their `scales`: the vector leg's rescoring score."""
    q = np.asarray(query, dtype=np.float32)
    rows = np.asarray(values, dtype=np.float32).reshape(-1, q.shape[0])
    return (rows @ q) * np.asarray(scales, dtype=np.float32)


def exact_int8_top_k(
    query: Sequence[float] | np.ndarray, values: np.ndarray, scales: np.ndarray, k: int
) -> list[int]:
    """The indexes of the `k` best rows of `values` by `dot`, best first, ties in row order:
    the exact int8 scan recall is measured against (design §4.4)."""
    scores = dot(query, values, scales)
    return [int(i) for i in np.argsort(-scores, kind="stable")[:k]]


def _words(bits: np.ndarray) -> tuple[int, ...]:
    """`bits` (one bool a dimension) as 64-bit words, bit `j` of word `w` dimension
    `64 * w + j`; the last word's bits past the width are 0."""
    padded = np.zeros(-(-bits.shape[0] // _WORD_BITS) * _WORD_BITS, dtype=np.uint8)
    padded[: bits.shape[0]] = bits
    return tuple(
        int(w) for w in np.packbits(padded, bitorder="little").view("<u8").astype(np.uint64)
    )


def sign_code(values: np.ndarray) -> tuple[int, ...]:
    """The sign code of a vector of record's int8 `values`: a bit set where the value is
    above 0, one a dimension. From the int8 values, not the float vector, so a code
    recomputed from a stored `vectors` row equals the one its writer inserted."""
    return _words(np.asarray(values) > 0)


def query_levels(query: Sequence[float] | np.ndarray) -> QueryWords:
    """`query` scaled by its largest magnitude to integer levels -7..7, the largest at 7,
    with the words `code_score` counts against a code."""
    q = np.asarray(query, dtype=np.float32)
    top = np.abs(q).max(initial=0.0)
    levels = (
        np.rint(q / top * QUERY_LEVELS).astype(np.int8)
        if top > 0
        else np.zeros(q.shape, dtype=np.int8)
    )
    magnitude = np.abs(levels.astype(np.int16))
    pos = tuple(_words((levels > 0) & ((magnitude >> j) & 1 == 1)) for j in range(QUERY_BITS))
    neg = tuple(_words((levels < 0) & ((magnitude >> j) & 1 == 1)) for j in range(QUERY_BITS))
    return QueryWords(levels, pos, neg)


def code_score(code: Sequence[int], query: QueryWords) -> int:
    """Σ_j 2^j (popcount(code ∧ pos_j) − popcount(code ∧ neg_j)) over the three magnitude
    bits: Σ_i level_i · bit_i, the 4-bit query's dot product with the code's set bits. It
    is affine in that query's dot product with sign(x), so it ranks rows alike; the vector
    leg's six bit-count sums in SQL equal it."""
    total = 0
    for j in range(QUERY_BITS):
        ones = sum((c & p).bit_count() for c, p in zip(code, query.pos[j], strict=True))
        minus = sum((c & n).bit_count() for c, n in zip(code, query.neg[j], strict=True))
        total += (ones - minus) << j
    return total


def code_scores(codes: np.ndarray, query: QueryWords) -> np.ndarray:
    """`code_score` of each row of `codes` (uint64 words, one code a row), at once."""
    rows = np.asarray(codes, dtype=np.uint64)
    total = np.zeros(rows.shape[0], dtype=np.int64)
    for j in range(QUERY_BITS):
        for words, sign in ((query.pos[j], 1), (query.neg[j], -1)):
            masked = rows & np.asarray(words, dtype=np.uint64)
            ones = _BYTE_BITS[masked.view(np.uint8)].reshape(rows.shape[0], -1).sum(axis=1)
            total += sign * (ones << j)
    return total


@dataclass(frozen=True)
class StoredVector:
    """A chunk's vector of record as `vectors` holds it, with the digest of the input it
    was embedded from."""

    chunk: int
    vector: Int8Vector
    input_hmac: bytes


def match(stored: Sequence[StoredVector], digests: Sequence[bytes]) -> list[StoredVector | None]:
    """For each digest, of a new version's embedding input under the live version's
    document key, the live version's stored vector embedded from the same input, or None:
    the inputs an edit left alone keep their vectors."""
    by_digest = {s.input_hmac: s for s in stored}
    return [by_digest.get(d) for d in digests]

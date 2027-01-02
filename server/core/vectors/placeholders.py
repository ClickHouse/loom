"""Fixed-length placeholders for missing vectors.

The `Quantized(...)` codec demands that every row of a coded
column carries exactly the declared dimension (else code 190), and
`loom.memory_embeddings` holds stub rows whose `embedding` is empty
(`embedding_dim = 0`, the embed worker's queue) and rows whose
`memory_key_embedding` is `[]`. A coded table cannot hold them, and any
writer emitting an empty vector would fail its INSERT.

Every insert into
`loom.memory_embeddings` replaces an empty vector with a zero vector of the
width its coded column was created at (`settings.embedding_dim` before the
columns are probed). The `*_dim` columns stay what the writer
set (0 for a stub), and they are what reads trust: every leg filters
`embedding_dim > 0`, and the key axis takes the key vector
only when `memory_key_embedding_dim` matches the query. A zero vector is
therefore never scored. Cost: ~6 KB per placeholder row (bf16 × 3072).

The codec rebuild runner refuses to swap while any row written in the last hour still
carries an empty vector.
"""

from __future__ import annotations

from functools import cache
from typing import Any, Final

from server.core.vectors import codes_state
from server.core.vectors.code_tables import is_chunks_table, vector_dim_for_table

PLACEHOLDER_COLUMNS: dict[str, tuple[str, ...]] = {
    "loom.memory_embeddings": ("embedding", "memory_key_embedding"),
    # Every vector table moves onto the coded layout, so every
    # vector column gets the same placeholder rule. All carry embedding_dim
    # vectors of the one configured model.
    "loom.memory_chunks": ("embedding",),
    "loom.code_chunks": ("embedding",),
    "loom.entity_vectors": ("entity_embedding",),
    "loom.session_summaries": ("summary_embedding",),
    "loom.conversation_embeddings": ("embedding",),
    "loom.chunks": ("embedding",),
    # A write copies only chunk rows that carry a vector; the rule keeps it that way
    # on the coded column.
    "loom.chunk_ivf": ("embedding",),
    # The memory copies take only rows that carry a vector, as `loom.chunk_ivf` does.
    "loom.memory_ivf": ("embedding",),
    "loom.memory_chunk_ivf": ("embedding",),
    "loom.entity_summaries": ("summary_embedding",),
    # code_answers writes a stub row with an empty question_embedding
    # (code_repo defaults), and an importer fills categories from a foreign
    # export.
    "loom.code_answers": ("question_embedding",),
    "loom.categories": ("embedding",),
    # The file cards fill code_summaries' vector; a placeholder for the
    # structural rows (about a quarter carry `[]`) is what lets the table take
    # the codec.
    "loom.code_summaries": ("embedding",),
    # The tracker_embed pass always writes a full vector; the rule keeps it that
    # way on the coded column.
    "loom.qa_item_embeddings": ("embedding",),
}


def placeholder(dim: int) -> list[float]:
    return [0.0] * int(dim)


@cache
def _shared_placeholder(dim: int) -> list[float]:
    # One list per width for every padded row; nothing writes into it.
    return placeholder(dim)


def _placeholder_spec(table: str) -> tuple[str, tuple[str, ...], int]:
    """(qualified table, placeholder columns, width when not coded)."""
    from server.settings import settings

    full = table if "." in table else f"loom.{table}"
    dim = int(settings.embedding_dim)
    if full in PLACEHOLDER_COLUMNS:
        return full, PLACEHOLDER_COLUMNS[full], dim
    if is_chunks_table(full):
        # A second model's chunk table carries that model's
        # width; the map says which, and the placeholder must match it.
        return full, PLACEHOLDER_COLUMNS["loom.code_chunks"], vector_dim_for_table(full) or dim
    return full, (), dim


# The tables whose empty vectors are padded only where their column is read as coded:
# a plain column stores an empty array as it is, which costs nothing, and its rows of a
# namespace whose vector is in the copy (`loom.chunk_ivf`) are written empty. A coded one
# refuses it (code 190), and the insert pads again once that refusal has read its width
# (`ch._insert_batch`).
PAD_WHEN_CODED: frozenset[str] = frozenset({"loom.chunks"})

# The ClickHouse value a statement writes for a vector a row stores elsewhere: a chunk of
# `loom.chunks` whose vector is in its copy row. A plain column stores its size alone; a
# coded one refuses it.
EMPTY_VECTOR_SQL: Final = "CAST([] AS Array(BFloat16))"


def no_vector_sql(coded_width: int | None) -> str:
    """What a statement writes for a vector a row stores elsewhere: `EMPTY_VECTOR_SQL` in a
    plain column (`coded_width` None), and in a coded one, which refuses it, the zeros of
    the column's width, the placeholder an insert pads an empty vector to there
    (`pad_rows`)."""
    if coded_width is None:
        return EMPTY_VECTOR_SQL
    return f"CAST(arrayWithConstant({int(coded_width)}, toBFloat16(0)) AS Array(BFloat16))"


def placeholder_width(table: str, column: str) -> int:
    """The width of a placeholder in `table.column`. A placeholder is never scored: it
    takes the width its coded column was created at, so a write without a vector is never
    refused for its width. 0 for a table of `PAD_WHEN_CODED` whose column is not read as
    coded: its empty vectors stay empty."""
    full, _, dim = _placeholder_spec(table)
    stored = codes_state.stored_width(full, column)
    if full in PAD_WHEN_CODED:
        return stored or 0
    return stored or dim


def placeholder_columns(table: str) -> tuple[str, ...]:
    """The columns of `table` whose empty vectors an insert pads (`pad_rows`); none for a
    table without a vector column."""
    return _placeholder_spec(table)[1]


def pad_rows(table: str, rows: list[dict[str, Any]]) -> list[tuple[int, str]]:
    """Replace empty vectors in `rows` (in place) for a table that has
    placeholder columns. Returns the (row index, column) of each placeholder."""
    padded: list[tuple[int, str]] = []
    for c in placeholder_columns(table):
        width = placeholder_width(table, c)
        if width <= 0:
            continue
        for i, r in enumerate(rows):
            if c in r and not r[c]:
                r[c] = _shared_placeholder(width)
                padded.append((i, c))
    return padded


def unpad(rows: list[dict[str, Any]], padded: list[tuple[int, str]]) -> None:
    """Empty the placeholders `pad_rows` wrote, to size them again."""
    for i, c in padded:
        rows[i][c] = []

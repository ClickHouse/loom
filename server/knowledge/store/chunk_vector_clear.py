"""The statements of the clear pass (`server/knowledge/workers/chunk_vector_clear.py`):
whether `loom.chunks.embedding` is plain, the partitions that still hold a vector of a
namespace whose vector is in `loom.chunk_ivf` (`vector_copy.drops_vector`), whether the
table has an unfinished mutation, and the mutation that empties those vectors in one
partition.

The reads and the mutation name no org: the pass is the worker's own, over every
namespace. An access mirror's and a derived shadow's chunks keep their vectors
(`vector_copy.keeps_vector_sql`).
"""

from __future__ import annotations

import re
from typing import Final

from server.core.repo_base import _CHClient, _default_client
from server.core.vectors.placeholders import EMPTY_VECTOR_SQL
from server.knowledge.domain.vector_copy import keeps_vector_sql

# The partition id of `loom.chunks`, whose key is `toYYYYMM(created_at)`. The mutation
# names its partition as a literal, which no query parameter can stand for.
PARTITION_ID: Final = re.compile(r"[0-9]{6}")

_DROPPED: Final = f"notEmpty(embedding) AND NOT {keeps_vector_sql()}"

PLAIN = (
    "SELECT compression_codec FROM system.columns WHERE database = currentDatabase() "
    "AND table = 'chunks' AND name = 'embedding'"
)
# `notEmpty` on an array reads its sizes subcolumn alone, never the vectors.
PENDING = (
    f"SELECT _partition_id AS p, count() AS n FROM loom.chunks WHERE {_DROPPED} "
    "GROUP BY p ORDER BY p SETTINGS optimize_functions_to_subcolumns = 1"
)
UNFINISHED = (
    "SELECT count() AS n FROM system.mutations "
    "WHERE database = currentDatabase() AND table = 'chunks' AND NOT is_done"
)
# Rewrites the `embedding` files of the partition's parts that hold such a vector; no
# skip index of the table names the column. Not waited for.
CLEAR = (
    f"ALTER TABLE loom.chunks UPDATE embedding = {EMPTY_VECTOR_SQL} "
    "IN PARTITION ID '{partition}' WHERE " + _DROPPED + " SETTINGS mutations_sync = 0"
)


async def plain_column(ch: _CHClient | None = None) -> bool:
    """Whether `loom.chunks.embedding` has no `Quantized` codec: a coded column refuses
    an empty array, and its vectors leave when the table is rebuilt plain."""
    row = await (ch or _default_client()).query_one(PLAIN)
    return row is not None and "Quantized(" not in str(row["compression_codec"])


async def pending_partitions(ch: _CHClient | None = None) -> list[tuple[str, int]]:
    """Each partition that holds a chunk vector to empty, with how many, oldest first."""
    rows = await (ch or _default_client()).query_all(PENDING)
    return [(str(r["p"]), int(r["n"])) for r in rows]


async def other_mutations(ch: _CHClient | None = None) -> int:
    """The unfinished mutations of `loom.chunks`: an erasure's, or an earlier clear."""
    row = await (ch or _default_client()).query_one(UNFINISHED)
    return int((row or {}).get("n") or 0)


async def clear(partition: str, ch: _CHClient | None = None) -> None:
    """Send the mutation that empties the vectors of one partition (`PENDING`), not
    waited for. A partition id of any other form than `PARTITION_ID` raises
    `ValueError`."""
    if not PARTITION_ID.fullmatch(partition):
        raise ValueError(f"not a partition id of loom.chunks: {partition!r}")
    await (ch or _default_client()).execute(CLEAR.replace("{partition}", partition))

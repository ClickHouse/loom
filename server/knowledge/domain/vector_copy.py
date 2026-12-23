"""The narrow coded copy of each document chunk's vector (`loom.chunk_ivf`): when a
write takes one, what its row holds, and the answer to a write whose copy failed.

The copy holds one row per chunk row version that carries a vector, under the chunk's
key and identity, with the chunk's label columns, its hidden flag and its retention
stamps. Its vector column has a `Quantized` codec where the server has one, so a scan
of it reads codes before full vectors. No read takes it yet.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Final

from server.core import label_scope

# The migration that adds the table (schemas/migrations/361_chunk_ivf.sql). A write
# takes copy rows only once every live replica runs it: an older replica's erasure has
# no step for the table. Tied to the file by tests/unit/test_vector_copy_rows.py.
COPY_MIGRATION: Final = 361

# The columns a write sets; `ch.insert` adds the retention stamps (`STAMPED_TABLES`) and
# the table's default places the row's partition.
COPY_COLUMNS: Final = (
    "org",
    "namespace",
    "embedding_model",
    "set_id",
    "cid",
    "band",
    "source_uri",
    "chunk_idx",
    "doc_version",
    "hidden",
    "agent",
    "user_id",
    "session_id",
    *label_scope.DEPENDENT_COLUMNS,
    "embed_input_sha256",
    "embedding",
    "created_at",
)

COPY_NOT_WRITTEN: Final = (
    "The write stopped before any chunk was stored: the vector copy of its namespace "
    "could not be written. Retry the write."
)


def carries_vector(row: Mapping[str, Any]) -> bool:
    """Whether a chunk row holds a vector: a width, and as many values. A stub (a chunk
    stored before its vector) holds none."""
    dim = int(row.get("embedding_dim") or 0)
    return dim > 0 and len(row.get("embedding") or ()) == dim


def copy_rows(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One copy row per chunk row that carries a vector, whatever its namespace's search
    method. The org, namespace, key, identity, label columns and hidden flag are the
    chunk row's own; `set_id`, `cid` and `band` are 0, which places the row in its
    namespace's shared partition."""
    return [
        {
            "org": r["org"],
            "namespace": r["namespace"],
            "embedding_model": r["embedding_model"],
            "set_id": 0,
            "cid": 0,
            "band": 0,
            "source_uri": r["source_uri"],
            "chunk_idx": int(r["chunk_idx"]),
            "doc_version": int(r["doc_version"]),
            "hidden": int(r.get("hidden") or 0),
            "agent": r["agent"],
            "user_id": r["user_id"],
            "session_id": r["session_id"],
            **label_scope.carried(r, label_scope.DEPENDENT_COLUMNS),
            "embed_input_sha256": r.get("embed_input_sha256") or "",
            "embedding": r["embedding"],
            "created_at": r["created_at"],
        }
        for r in rows
        if carries_vector(r)
    ]

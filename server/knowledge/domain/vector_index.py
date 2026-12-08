"""A namespace's document vector index: its state slots and what a write copies into it.

`loom.chunk_vector_state` holds at most three rows per namespace, one per slot. Each
slot has one kind of writer, so no writer overwrites another's fact:

- `method`: the namespace's document vector search method, `brute_force` or `hnsw`.
- `reset`: a request to build the index again from an empty partition; its `detail`
  holds the reason.
- `build`: what the index build did. Its `detail` holds `fill_started_at`, when its
  last fill statement started, by ClickHouse's clock.

`written_at` is the row's version: the newest row of a slot wins. A reset takes the
later of the clock of the ClickHouse replica that runs its insert and one millisecond
after the slot's newest row, so the resets of a namespace order as they were written
whatever the replicas' clocks, where the statement's sequentially consistent read sees
every acknowledged insert (ClickHouse Cloud and a single server). Rows of two slots
written on two replicas order by those replicas' clocks.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Final

# The migration that creates `loom.chunk_vector_state`. A build that reports it writes
# an index row with every chunk of a namespace whose method is `hnsw` and runs the
# erasure step that resets the index.
VECTOR_INDEX_MIGRATION: Final = 155  # tests/unit/test_vector_index_state.py ties it to the file

METHOD: Final = "method"
RESET: Final = "reset"
BUILD: Final = "build"
SLOTS: Final = (METHOD, RESET, BUILD)

BRUTE_FORCE: Final = "brute_force"
HNSW: Final = "hnsw"

# Why an index is built again.
RESET_ERASURE: Final = "erasure"
RESET_REEMBED: Final = "reembed"
# An erasure's reset says whether its partition drop is still to come, so a saga that
# stopped between the drop and its second reset writes that reset when it resumes.
DROP_PENDING: Final = "pending"
DROP_DONE: Final = "done"

# How long a process serves the state it read. An index is whole only once this
# period and a write's time limit have passed since its method row changed.
# not a setting: the wait before an index is called whole is derived from it.
STATE_CACHE_SECONDS: Final = 30.0
# The time limit of one fill statement of the index build. No partition is dropped
# inside it, so no fill statement that read a chunk commits after a drop.
# not a setting: the fill statement and every wait before a drop share it.
FILL_TIME_LIMIT_SECONDS: Final = 120
# The key of a `build` row's `detail` that holds the start of its last fill statement.
FILL_STARTED_AT: Final = "fill_started_at"

INDEX_NOT_WRITTEN: Final = (
    "The namespace's vector index could not be written. Retry, or set the namespace's "
    "document vector search method to brute_force."
)

# What an index row copies from the chunk row it mirrors: the key and the identity
# columns. `actor` and `source_class` stay in `loom.chunks`, where every read that
# returns a chunk takes them from.
INDEX_COLUMNS: Final = (
    "org",
    "namespace",
    "embedding_model",
    "source_uri",
    "chunk_idx",
    "doc_version",
    "agent",
    "user_id",
    "session_id",
    "embedding",
)


def indexed_namespaces(rows: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    """The namespaces whose `method` row says `hnsw`, from an org's state rows (the
    newest row of each slot, as a `FINAL` read returns them)."""
    return frozenset(
        str(r["namespace"]) for r in rows if r.get("slot") == METHOD and r.get("value") == HNSW
    )


def index_rows(
    rows: Iterable[Mapping[str, Any]], *, namespaces: frozenset[str], model: str, width: int
) -> list[dict[str, Any]]:
    """The index rows of a chunk batch: one for every chunk row of a namespace in
    `namespaces` whose vector is `model`'s and `width` wide, the width the index is
    declared for. Rows of another model, or of another width than the index's, get no
    index row: a partition holds one model, and a part that holds a vector of another
    width cannot be merged into a part with a graph."""
    return [
        {column: r[column] for column in INDEX_COLUMNS}
        for r in rows
        if r["namespace"] in namespaces
        and r["embedding_model"] == model
        and r["embedding_dim"] == width
        and len(r["embedding"]) == width
    ]

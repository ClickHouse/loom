"""The coded copies of memory's `ivf` scopes: `loom.memory_ivf`, a row for each indexed
version of `loom.memory_embeddings` in a namespace whose memory scopes are `ivf`, with its
key vector beside it as a second row (`leg` 'key'), and `loom.memory_chunk_ivf`, a row for
each chunk row of `loom.memory_chunks` in a namespace whose `chunks` scope is `ivf`. Each
row is filed under a cluster (`cid`) of its namespace's serving generation, or in the
fresh tier (`cid` 0), which every read probes.

A copy proposes keys and distances, as the graph tables do, and the base table decides
what a search serves: a version a revision replaced keeps its row in its old cluster
until the build's audit deletes it by key (`DEAD_ROWS_SHARE`), and the keyed read of
the base table's live heads drops what it proposes meanwhile.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

from server.memory.domain.chunk_vector_index import COPIED_COLUMNS as CHUNK_COPIED_COLUMNS
from server.memory.domain.vector_index import COPIED_COLUMNS, servable

# The migration that creates both copies. A process below it writes memories and chunks
# with no copy row, so no `ivf` build of memory begins while one is live, no search reads
# a memory copy, and `knowledge.vector_search_set` refuses `ivf` for memory until no such
# process is live (`instances.fleet_at`). tests/unit/test_memory_vector_copy.py ties it to
# the file.
MEMORY_COPY_MIGRATION: Final = 466

COPY_TABLE: Final = "loom.memory_ivf"
CHUNK_COPY_TABLE: Final = "loom.memory_chunk_ivf"

# The scope of the chunk index's slots and centroids (`methods.MEMORY_CHUNK_SCOPE`).
CHUNK_SCOPE: Final = "chunks"

# (org, namespace, model): what a row's cluster is assigned under.
ClusterKey = tuple[str, str, str]


def carries_vector(row: Mapping[str, Any]) -> bool:
    """Whether a row holds a vector: a width, and as many values. A stub holds none."""
    dim = int(row.get("embedding_dim") or 0)
    return dim > 0 and len(row.get("embedding") or ()) == dim


def cluster_key(row: Mapping[str, Any]) -> ClusterKey:
    return (str(row["org"]), str(row["namespace"]), str(row["embedding_model"]))


def copy_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    namespaces: frozenset[tuple[str, str]],
    key_leg: bool,
    clusters: Mapping[ClusterKey, Sequence[int]] | None = None,
) -> list[dict[str, Any]]:
    """The `loom.memory_ivf` rows of a batch of `loom.memory_embeddings` rows: a value row
    for every row that meets the row predicate (`vector_index.servable`) and carries a
    vector, of an (org, namespace) in `namespaces`, and with `key_leg` a key row beside it
    when its key vector has the value vector's width. A row whose (org, namespace, model)
    is in `clusters` takes the next of its cluster ids, value and key rows in their order,
    as the writer's assignment gave them (`vectors_to_assign`); any other row the fresh
    tier. `ch.insert` stamps the retention columns, as it stamps the source row's;
    `part_key` is the table's default."""
    clusters = clusters or {}
    taken: dict[ClusterKey, int] = {}
    out: list[dict[str, Any]] = []
    for r in rows:
        if (str(r["org"]), str(r["namespace"])) not in namespaces:
            continue
        if not servable(r) or not carries_vector(r):
            continue
        copied = {column: r[column] for column in COPIED_COLUMNS}
        legs = [("value", r["embedding"])]
        key_vector = r.get("memory_key_embedding") or ()
        if key_leg and len(key_vector) == len(r["embedding"]) == r.get("memory_key_embedding_dim"):
            legs.append(("key", key_vector))
        key = cluster_key(r)
        for leg, vector in legs:
            cid = 0
            ids = clusters.get(key)
            if ids is not None:
                cid = int(ids[taken.get(key, 0)])
                taken[key] = taken.get(key, 0) + 1
            out.append({**copied, "embedding": vector, "leg": leg, "set_id": 0, "cid": cid})
    return out


def vectors_to_assign(
    rows: Iterable[Mapping[str, Any]], *, namespaces: frozenset[tuple[str, str]], key_leg: bool
) -> dict[ClusterKey, list[Sequence[float]]]:
    """The vectors `copy_rows` files, by (org, namespace, model), in the order it files
    them: what a writer assigns to the clusters of each one's serving generation."""
    out: dict[ClusterKey, list[Sequence[float]]] = {}
    for row in copy_rows(rows, namespaces=namespaces, key_leg=key_leg):
        out.setdefault(cluster_key(row), []).append(row["embedding"])
    return out


def chunk_copy_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    namespaces: frozenset[tuple[str, str]],
    clusters: Mapping[ClusterKey, Sequence[int]] | None = None,
) -> list[dict[str, Any]]:
    """The `loom.memory_chunk_ivf` rows of a batch of `loom.memory_chunks` rows: one for
    every row with no tombstone, an explicit `created_at` (its version) and a vector, of
    an (org, namespace) in `namespaces`, filed as `copy_rows` files them."""
    clusters = clusters or {}
    taken: dict[ClusterKey, int] = {}
    out: list[dict[str, Any]] = []
    for r in rows:
        if (str(r["org"]), str(r["namespace"])) not in namespaces:
            continue
        if r.get("tombstoned_at") is not None or r.get("created_at") is None:
            continue
        if not carries_vector(r):
            continue
        key = cluster_key(r)
        cid = 0
        ids = clusters.get(key)
        if ids is not None:
            cid = int(ids[taken.get(key, 0)])
            taken[key] = taken.get(key, 0) + 1
        copied = {column: r[column] for column in CHUNK_COPIED_COLUMNS}
        out.append({**copied, "set_id": 0, "cid": cid})
    return out


def chunk_vectors_to_assign(
    rows: Iterable[Mapping[str, Any]], *, namespaces: frozenset[tuple[str, str]]
) -> dict[ClusterKey, list[Sequence[float]]]:
    """The vectors `chunk_copy_rows` files, by (org, namespace, model), in its order."""
    out: dict[ClusterKey, list[Sequence[float]]] = {}
    for row in chunk_copy_rows(rows, namespaces=namespaces):
        out.setdefault(cluster_key(row), []).append(row["embedding"])
    return out

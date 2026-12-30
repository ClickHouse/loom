"""The coded copies of memory's `ivf` scopes: `loom.memory_ivf`, a row for each indexed
version of `loom.memory_embeddings` in a namespace whose memory scopes are `ivf`, with its
key vector beside it as a second row (`leg` 'key'), and `loom.memory_chunk_ivf`, a row for
each chunk row of `loom.memory_chunks` in a namespace whose `chunks` scope is `ivf`. A
write files each row in the fresh tier (`cid` 0), which every read probes, under the band
the namespace's copy holds, and the namespace's `ivf` build moves it into its cluster. A
derived shadow's memories are copied too while its target's scope `derived` is `ivf`,
each row in its memory's label set (`set_id`, `vi.copy_set_id`), so a reader's label sets
are key ranges of the copy; every other namespace's rows are in set 0.

A copy proposes keys and distances, as the graph tables do, and the base table decides
what a search serves: a version a revision replaced keeps its row in its old cluster
until the build deletes it by key (at a fill, or at an audit past `DEAD_ROWS_SHARE`),
and the keyed read of the base table's live heads drops what it proposes meanwhile.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Final

from server.core.vectors.index.domain import copy_set_id
from server.memory.domain.chunk_vector_index import COPIED_COLUMNS as CHUNK_COPIED_COLUMNS
from server.memory.domain.vector_index import COPIED_COLUMNS, servable

# The migration that creates both copies. A process below it writes memories and chunks
# with no copy row, so no `ivf` build of memory begins while one is live, no search reads
# a memory copy, and `knowledge.vector_search_set` refuses `ivf` for memory until no such
# process is live (`instances.fleet_at`). tests/unit/test_memory_vector_copy.py ties it to
# the file.
MEMORY_COPY_MIGRATION: Final = 469
# The migration from which a write copies a derived shadow's memories, in their label sets,
# and an erasure that reaches them deletes the clusters its target holds of them. A
# process below it writes a shadow's memories with no copy row and leaves those
# centroids, so no set of `ivf` on memory's scope `derived` is accepted, no build
# clusters a shadow and no search reads a shadow's clusters while one is live
# (`instances.fleet_at`). tests/unit/test_memory_shadow_clusters.py ties it to the file.
MEMORY_SHADOW_MIGRATION: Final = 516

COPY_TABLE: Final = "loom.memory_ivf"
CHUNK_COPY_TABLE: Final = "loom.memory_chunk_ivf"


def band_of(value: str) -> int:
    """The band a copy's `band` row names by its value: the first of the band's
    partitions, or 0, the shared buckets, for no row, an emptied one, or a training the
    part budget held to them."""
    return int(value) if value.isdecimal() else 0


def carries_vector(row: Mapping[str, Any]) -> bool:
    """Whether a row holds a vector: a width, and as many values. A stub holds none."""
    dim = int(row.get("embedding_dim") or 0)
    return dim > 0 and len(row.get("embedding") or ()) == dim


def copy_rows(
    rows: Iterable[Mapping[str, Any]], *, bands: Mapping[tuple[str, str], int], key_leg: bool
) -> list[dict[str, Any]]:
    """The `loom.memory_ivf` rows of a batch of `loom.memory_embeddings` rows, in the fresh
    tier: a value row for every row that meets the row predicate
    (`vector_index.servable`) and carries a vector, of an (org, namespace) `bands` holds,
    under its band there, and with `key_leg` a key row beside it when its key vector has
    the value vector's width. Each row is in its memory's set (`vi.copy_set_id`): a
    shadow's label set, else 0. `ch.insert` stamps the retention columns, as it stamps
    the source row's; `part_key` is the table's default."""
    out: list[dict[str, Any]] = []
    for r in rows:
        band = bands.get((str(r["org"]), str(r["namespace"])))
        if band is None:
            continue
        if not servable(r) or not carries_vector(r):
            continue
        copied = {column: r[column] for column in COPIED_COLUMNS}
        legs = [("value", r["embedding"])]
        key_vector = r.get("memory_key_embedding") or ()
        if key_leg and len(key_vector) == len(r["embedding"]) == r.get("memory_key_embedding_dim"):
            legs.append(("key", key_vector))
        set_id = copy_set_id(str(r["namespace"]), label_set_id=int(r.get("label_set_id") or 0))
        for leg, vector in legs:
            out.append(
                {
                    **copied,
                    "embedding": vector,
                    "leg": leg,
                    "set_id": set_id,
                    "cid": 0,
                    "band": band,
                }
            )
    return out


def chunk_copy_rows(
    rows: Iterable[Mapping[str, Any]], *, bands: Mapping[tuple[str, str], int]
) -> list[dict[str, Any]]:
    """The `loom.memory_chunk_ivf` rows of a batch of `loom.memory_chunks` rows, in the
    fresh tier: one for every row with no tombstone, an explicit `created_at` (its
    version) and a vector, of an (org, namespace) `bands` holds, under its band there,
    each in set 0: no writer copies a shadow's chunks (`copy_writes.ivf_bands`)."""
    out: list[dict[str, Any]] = []
    for r in rows:
        band = bands.get((str(r["org"]), str(r["namespace"])))
        if band is None:
            continue
        if r.get("tombstoned_at") is not None or r.get("created_at") is None:
            continue
        if not carries_vector(r):
            continue
        copied = {column: r[column] for column in CHUNK_COPIED_COLUMNS}
        out.append({**copied, "set_id": 0, "cid": 0, "band": band})
    return out

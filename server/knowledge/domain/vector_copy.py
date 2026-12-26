"""The narrow coded copy of each document chunk's vector (`loom.chunk_ivf`): when a
write takes one, what its row holds, and the answer to a write whose copy failed.

The copy holds one row per chunk row version that carries a vector, under the chunk's
key and identity, with the chunk's label columns, its hidden flag and its retention
stamps; a derived shadow's chunks take none (`holds`). Its vector column has a
`Quantized` codec where the server has one, so a scan of it reads codes before full
vectors. A namespace whose method is `ivf` is read through it; a row of a clustered
namespace carries its cluster id and the namespace's band, and any other row the fresh
tier (`cid` 0), which every read probes.

Pure: no I/O.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

from server.core import label_scope, naming
from server.core.vectors.index.ivf import Assigned

# The migration that adds the table (schemas/migrations/361_chunk_ivf.sql). A write
# takes copy rows only once every live replica runs it: an older replica's erasure has
# no step for the table. Tied to the file by tests/unit/test_vector_copy_rows.py.
COPY_MIGRATION: Final = 361
# The migration past the first build whose erasure waits out the copy back-fill's batches
# and trainings and forgets the clusters it trains, and whose embedding rebuild empties
# the copies only once no search reads them as complete
# (schemas/migrations/370_copy_backfill_gate.sql): the back-fill begins
# (`vector_copy_backfill.gate_open`), and a read takes a chunk's vector from a copy
# (`vector_copy_fill.read_copies`), only once every live replica of every deployment
# runs it.
COPY_BACKFILL_MIGRATION: Final = 370
# The states of a namespace's copy, as the status, the gauge and the doctor line count
# them: 'waiting' (the upgrade that writes copies is not on every replica yet), 'queued'
# (a build slot is to come), 'backfilling' or 'ready'.
CopyState = Literal["waiting", "queued", "backfilling", "ready"]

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

# The columns that place a copy row: its cluster and its band.
_PLACED: Final = frozenset({"cid", "band"})

COPY_NOT_WRITTEN: Final = (
    "The write stopped before any chunk was stored: the vector copy of its namespace "
    "could not be written. Retry the write."
)


@dataclass(frozen=True)
class CopyRows:
    """Copy rows of `loom.chunk_ivf` as a condition with no org, namespace or model term,
    and its parameters: the rows an erasure step deletes in each namespace and model,
    which a re-centre's means leave out."""

    where: str
    params: Mapping[str, Any]


# The copy's table.
TABLE: Final = "loom.chunk_ivf"


def holds(namespace: str) -> bool:
    """Whether the copy holds a namespace's chunks: every namespace's but a derived
    shadow's. A shadow keeps no index state, and a search reads it by its scan alone,
    whatever reads its target, so a copy of it would be read by nothing."""
    return not naming.is_shadow(namespace)


def carries_vector(row: Mapping[str, Any]) -> bool:
    """Whether a chunk row holds a vector: a width, and as many values. A stub (a chunk
    stored before its vector) holds none."""
    dim = int(row.get("embedding_dim") or 0)
    return dim > 0 and len(row.get("embedding") or ()) == dim


def cluster_key(row: Mapping[str, Any]) -> tuple[str, str, str]:
    """The (org, namespace, model) a chunk row's cluster is assigned under."""
    return (str(row["org"]), str(row["namespace"]), str(row["embedding_model"]))


def copy_rows(
    rows: Iterable[Mapping[str, Any]],
    clusters: Mapping[tuple[str, str, str], Assigned] | None = None,
) -> list[dict[str, Any]]:
    """One copy row per chunk row that carries a vector, whatever its namespace's search
    method. The org, namespace, key, identity, label columns and hidden flag are the
    chunk row's own and `set_id` is 0. A row whose (org, namespace, model) is in
    `clusters` takes the next of its cluster ids, in the order of those rows that carry
    a vector, and its band; any other row `cid` and `band` 0, the fresh tier in its
    namespace's shared partition."""
    clusters = clusters or {}
    taken: Counter[tuple[str, str, str]] = Counter()
    out = []
    for r in rows:
        if not carries_vector(r):
            continue
        cid = band = 0
        key = cluster_key(r)
        assigned = clusters.get(key)
        if assigned is not None:
            cid, band = int(assigned.cids[taken[key]]), assigned.band
            taken[key] += 1
        out.append(_copy_row(r, cid, band))
    return out


def rewritten(row: Mapping[str, Any], cid: int, band: int) -> dict[str, Any]:
    """A copy row inserted again under the cluster `cid` and `band`: every other column,
    its set and its label columns among them, is the row's own."""
    return {c: row[c] for c in COPY_COLUMNS if c not in _PLACED} | {"cid": cid, "band": band}


def _copy_row(r: Mapping[str, Any], cid: int, band: int) -> dict[str, Any]:
    """The copy row of the chunk row `r` under the cluster `cid` and `band`."""
    return {
        "org": r["org"],
        "namespace": r["namespace"],
        "embedding_model": r["embedding_model"],
        "set_id": 0,
        "cid": cid,
        "band": band,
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

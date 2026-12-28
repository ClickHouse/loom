"""The narrow coded copy of each document chunk's vector (`loom.chunk_ivf`): when a
write takes one, what its row holds, when a namespace's copy is complete, and the answer
to a write whose copy failed.

A copy row holds the vector of one chunk row version, under the chunk's key and identity,
with the chunk's label columns, its hidden flag and its retention stamps, a derived
shadow's chunks too. A row's `set_id` is its access set in an access mirror and its label
set in a derived shadow (`vi.copy_set_id`), so a reader's sets are key ranges of the copy.
A namespace's copy is complete when it holds a row for each of its chunk rows no erasure
stamped, a retired version's too, of a model the copies are for, whose write carried a
vector the copy can hold (an `embedding_dim` above 0, a vector of that length and, in a
coded copy, the codec's width), though the chunk row may store it empty. The models the
copies are for are those their `ready` rows name, or every model the chunks hold while
none does (`prechecks.copy_backfill_complete`). Every chunk write takes its copy rows
first, and the runner of `VECTORS_IN_COPY_MIGRATION` completes every copy no back-fill
completed before it applies the file, so from then on every copy is complete but a
derived shadow's. A chunk vector of another width, or of a model the copies are not for,
may have no copy row. The copy's vector column has a `Quantized` codec where the server
has one, so a scan of it reads codes before full vectors. A namespace whose method is
`ivf` is read through the copy; a row of a clustered namespace carries its cluster id and
the namespace's band, and any other row the fresh tier (`cid` 0), which every read
probes.

A shadow's copy is complete only once its fill has run (`server/knowledge/app/
shadow_copy.py`): no build before `SHADOW_COPY_MIGRATION` writes a shadow's copy rows. So
a shadow keeps its chunks' vectors (`drops_vector`), and a read of a vector by its key
and a copy of a shadow's chunks take a shadow's from its chunks (`complete`).

Pure: no I/O.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

from server.core import label_scope, naming
from server.core.vectors.index.domain import copy_set_id
from server.core.vectors.index.ivf import Assigned

# The migration past which, once every live replica of every deployment runs it, a write
# stores no vector in `loom.chunks` for a chunk of a namespace whose vector is in the copy
# (`drops_vector`) (schemas/migrations/441_chunk_vectors_in_copy.sql). Before it applies
# the file, its runner completes every copy no back-fill completed
# (`prechecks.copy_backfill_complete`), so from then on every copy is complete. The rows
# written before keep their vectors until the clear pass empties them, behind the same
# gate, on a plain `chunks.embedding`, or `scripts/ops/vector_codec_rebuild.py --plain`
# rebuilds a coded one: an older build reads the chunks' vectors. Tied to the file by
# tests/unit/test_vector_copy_rows.py.
VECTORS_IN_COPY_MIGRATION: Final = 441
# The migration from which a chunk write of a derived shadow takes its copy row, stamped
# with its label set (schemas/migrations/508_shadow_chunks_in_copy.sql), and a shadow's
# copy is filled and read, each only while every live process runs it: an older build
# writes a shadow's chunks with none, and ranks a shadow's copy rows beside its chunks.
# Tied to the file by tests/unit/test_vector_copy_rows.py.
SHADOW_COPY_MIGRATION: Final = 508
# The migration from which a set takes `ivf` on the documents scope `derived` and the
# index worker clusters a shadow's copy rows (schemas/migrations/511_shadow_clusters_gate.sql),
# each only while every live process runs it: an older build's erasure deletes a shadow's
# copy rows and leaves its centroids. Tied to the file by tests/unit/test_vector_copy_rows.py.
SHADOW_CLUSTERS_MIGRATION: Final = 511
# The count of the migration ledger's rows of that file: 1 once the runner applied it,
# after it completed every copy no back-fill completed: every copy is then complete.
VECTORS_IN_COPY_RECORDED: Final = (
    "SELECT count() AS n FROM loom._migrations FINAL "
    "WHERE endsWith(filename, '_chunk_vectors_in_copy.sql')"
)
# The states of a namespace's copy in its status: 'ready', the one this server answers,
# since every chunk write stores its copy row first; 'waiting', 'queued' and
# 'backfilling' are those of a copy still being filled, which an older server answers
# during a rolling upgrade.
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


def complete(namespace: str) -> bool:
    """Whether the copy holds every chunk of a namespace that carries a vector, so a read
    takes the namespace's vectors from it alone: every namespace's but a derived
    shadow's. A shadow's chunks written while a process below `SHADOW_COPY_MIGRATION` was
    live reach the copy only through its fill, so a read of their vectors takes them from
    the chunks."""
    return not naming.is_shadow(namespace)


def drops_vector(namespace: str) -> bool:
    """Whether a chunk of `namespace` stores no vector in `loom.chunks`, its copy row
    holding it, once every live replica runs `VECTORS_IN_COPY_MIGRATION`: every
    namespace's but a derived shadow's, whose copy may lack it (`complete`), and an
    access mirror's, whose per-item read ranks its chunks' own vectors."""
    return complete(namespace) and not naming.is_mirror_name(namespace)


def keeps_vector_sql(column: str = "namespace") -> str:
    """The namespaces whose chunks keep their vectors (`drops_vector` false), as a
    ClickHouse term over `column`."""
    return f"({naming.mirror_name_sql(column)} OR {naming.shadow_name_sql(column)})"


def keyed_copy_sql(columns: str, pick: str, *, namespace: str, addresses: str) -> str:
    """A ClickHouse SELECT of `columns` over the copy rows of the chunk rows `pick`
    selects, one row a key: what a statement that copies chunks' vectors into another
    table reads them from, since a chunk of a namespace that drops its vector
    (`drops_vector`) has it only there. A derived shadow's are read from its chunks
    instead (`own_vectors_sql`). `pick` is a SELECT on `loom.chunks` of the
    chunks' `embedding_model`, `embedding_dim`, `source_uri`, `chunk_idx` and
    `doc_version` and whatever else `columns` names of them as `k.<column>`; the copy
    row's columns are `c.<column>`. The copy is read in the namespace `namespace` (a
    ClickHouse expression), at the `addresses` term over `c.source_uri`, which its
    `source_bloom` index prunes by, and only where it holds the chunk's own width. The
    copy streams on the left and the pick, a few narrow columns a row, is the joined
    table held in memory."""
    return (
        f"SELECT {columns} FROM {TABLE} AS c INNER JOIN ({pick}) AS k "
        "ON c.embedding_model = k.embedding_model AND c.source_uri = k.source_uri "
        "AND c.chunk_idx = k.chunk_idx AND c.doc_version = k.doc_version "
        f"WHERE c.org = {{org:String}} AND c.namespace = {namespace} AND {addresses} "
        "AND length(c.embedding) = k.embedding_dim "
        "LIMIT 1 BY c.source_uri, c.chunk_idx, c.doc_version"
    )


def own_vectors_sql(columns: str, pick: str) -> str:
    """`keyed_copy_sql` for a copy out of a derived shadow, whose copy may lack a chunk
    (`complete`) and whose chunks keep their vectors (`drops_vector`): a ClickHouse
    SELECT of `columns` over the chunk rows `pick` selects that hold a whole vector, one
    row a key. `pick` is `keyed_copy_sql`'s with the chunks' `embedding` as well, and any
    other chunk column `columns` names, such as the copy's `embed_input_sha256`; every
    column is `k.<column>`."""
    return (
        f"SELECT {columns} FROM ({pick}) AS k WHERE length(k.embedding) = k.embedding_dim "
        "LIMIT 1 BY k.source_uri, k.chunk_idx, k.doc_version"
    )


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
    sets: Mapping[tuple[str, str, str], int] | None = None,
) -> list[dict[str, Any]]:
    """One copy row per chunk row that carries a vector, whatever its namespace's search
    method. The org, namespace, key, identity, label columns and hidden flag are the
    chunk row's own. `set_id` is the access set `sets` gives the row's document, by
    (org, namespace, source_uri), in an access mirror, and the row's own label set in a
    derived shadow (`vi.copy_set_id`); 0 for any other row. A row whose (org, namespace,
    model) is in `clusters` takes the next of its cluster ids, in the order of those rows
    that carry a vector, and its band; any other row `cid` and `band` 0, the fresh tier
    in its namespace's shared partition."""
    clusters = clusters or {}
    sets = sets or {}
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
        at = (str(r["org"]), str(r["namespace"]), str(r["source_uri"]))
        set_id = sets.get(at, copy_set_id(at[1], label_set_id=int(r.get("label_set_id") or 0)))
        out.append(_copy_row(r, cid, band, set_id))
    return out


def rewritten(row: Mapping[str, Any], cid: int, band: int) -> dict[str, Any]:
    """A copy row inserted again under the cluster `cid` and `band`: every other column,
    its set and its label columns among them, is the row's own."""
    return {c: row[c] for c in COPY_COLUMNS if c not in _PLACED} | {"cid": cid, "band": band}


def _copy_row(r: Mapping[str, Any], cid: int, band: int, set_id: int) -> dict[str, Any]:
    """The copy row of the chunk row `r` in the set `set_id`, under the cluster `cid` and
    `band`."""
    return {
        "org": r["org"],
        "namespace": r["namespace"],
        "embedding_model": r["embedding_model"],
        "set_id": set_id,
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

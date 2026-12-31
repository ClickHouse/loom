"""A namespace's memory vector index: its `IndexSpec`, the row predicate a write and the
build's fill share, and the memory bounds of its build. The slots, the build's values
and the bounds every index shares are in `server/core/vectors/index/domain.py`.

`loom.memory_vectors` is a side copy of `loom.memory_embeddings`: it proposes keys,
versions and distances, and `loom.memory_embeddings` decides what a search serves. It
holds a row for every version that met the row predicate when it was written or
filled, and for each one whose key vector has the build's width a second row of that
vector (`leg` 'key'), so a row's 7-tuple (scope, agent, user_id, session_id,
memory_key, version, leg) names one row, and the index needs no `FINAL`. Key rows are
written once every live process runs `KEY_LEG_MIGRATION`. Each scope of a namespace is a
build unit (`MEMORY_INDEX.scopes`): its partitions are built, verified, turned off and
dropped apart under its own `build` row, and served by its own `method` row or else the
namespace's.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Final, Literal

from server.core.vectors.index.classes import (
    CHUNKS_SCOPE,
    CLASS_INDEXES,
    DERIVED_SCOPE,
    MEMORY_SCOPES,
    VectorClass,
)
from server.core.vectors.index.domain import IndexSpec, IndexState, candidate_count, scope_prefix
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain.memory_types import excluded_from_unfiltered_search
from server.memory.domain.temporal_sql import served_statuses

# The migration that adds `leg` to the index table and its staging table. No write sends a
# key row until every live process runs it, since a build of the release before counts a
# key row as a second row of its key. The index's migration is no earlier: a process below
# it writes memories with no key row, so no build begins or vouches for an index while one
# is live, a search reads no index vouched for before one's last beat, and the first pass
# after it builds such an index again with both legs. A build's fill therefore always
# copies both legs.
# tests/unit/test_memory_vector_legs.py ties it to the file.
KEY_LEG_MIGRATION: Final = 450
# The migration from which each scope of a namespace is a build unit of its own, with its
# own `build` row and partitions (`IndexSpec.scopes`). A process below it builds the
# namespace whole under the namespace's `build` row, which no scope's build reads, so it
# is the index's migration and its staging gate: no scope's build begins, moves on, is
# turned off or swept while one is live, and the first pass after it builds each scope's
# graph from its own rows. Every memory set of a method waits for it too, a scan as a
# graph: such a process would keep serving the graph of a scope set to a scan. While one
# is live, a write also copies its rows into the graph that process serves, and the
# budget counts that graph (`IndexSpec.scopes_migration`).
# tests/unit/test_schema_baseline.py ties it to the file.
SCOPE_BUILD_MIGRATION: Final = 492

MEMORY_INDEX: Final = IndexSpec(
    index_table="loom.memory_vectors",
    state_table="loom.memory_vector_state",
    migration=SCOPE_BUILD_MIGRATION,
    worker="memory_vector_index",
    staging_table="loom.memory_vectors_staging",
    staging_migration=SCOPE_BUILD_MIGRATION,  # tests/unit/test_vector_staging_structure.py
    scopes=MEMORY_SCOPES,
    scope_class="memory",
    scopes_migration=SCOPE_BUILD_MIGRATION,
    # A derived shadow's `ivf` build, under its target (`methods.MEMORY_SHADOW_BUILD_SLOT`),
    # a build unit of its own there whose purge requests a shadow's writers send
    # (`IndexSpec.shadow_unit`).
    side_builds=(scope_prefix("build", "memory") + DERIVED_SCOPE,),
    shadow_slots=f"memory/{DERIVED_SCOPE}",
)

# The migration that creates the chunk index table and its staging table. A process below
# it writes chunks with no index row, so no build begins or vouches for a chunk index while
# one is live, and no write sends a chunk index row before then either.
# tests/unit/test_memory_chunk_vectors.py ties it to the file.
CHUNK_INDEX_MIGRATION: Final = 458

# The graph index of a namespace's memory chunks (`chunk_vector_index`), the memory scope
# `chunks`. It shares the memory index's state table and follows the two memory scopes
# (`IndexSpec.follows`): it is built while either scope's method is `hnsw`, its own
# `method` row or with none the namespace's, and a reset of the namespace (an erasure, an
# embedding rebuild) or its own reset builds it again, which a scope's set writes when
# it turns the chunk method to `hnsw` or the chunk build failed
# (`methods.Switch.followers`). A namespace with no scope row, as every one is while a
# process below `SCOPE_BUILD_MIGRATION` is live (no memory set is written before then),
# follows the namespace's `method` and `reset` rows alone, as that process's chunk index
# does. Its `build` and `reset` rows and its purge requests are its own
# (`IndexSpec.own_slots`, `IndexSpec.own_reset`): `<kind>/memory/chunks`.
MEMORY_CHUNK_INDEX: Final = IndexSpec(
    index_table="loom.memory_chunk_vectors",
    state_table="loom.memory_vector_state",
    migration=CHUNK_INDEX_MIGRATION,
    worker="memory_vector_index",
    staging_table="loom.memory_chunk_vectors_staging",
    staging_migration=CHUNK_INDEX_MIGRATION,  # tests/unit/test_vector_staging_structure.py
    scope_class="memory",
    own_slots="memory/chunks",
    follows=MEMORY_SCOPES,
)
# The memory indexes: a write, a purge or an erasure of memory reaches both.
MEMORY_SPECS: Final = (MEMORY_INDEX, MEMORY_CHUNK_INDEX)

# Every index of the deployment. Their graphs share ClickHouse's vector index cache, so
# the memory budget counts the graphs of all of them, for a build and for
# `knowledge.vector_search_set` alike.
INDEX_SPECS: Final = (DOCUMENT_INDEX, *MEMORY_SPECS, *CLASS_INDEXES.values())


def state_spec(cls: VectorClass) -> IndexSpec:
    """The spec whose state table holds the class's method slots (`classes.CLASS_TABLES`):
    memory's and the documents' own, and each other class's index of its own."""
    if cls == "memory":
        return MEMORY_INDEX
    return DOCUMENT_INDEX if cls == "documents" else CLASS_INDEXES[cls]


def scope_spec(cls: VectorClass, scope: str) -> IndexSpec:
    """The spec whose state holds a scope's method and build rows: the chunk index's for
    memory's `chunks`, which reads the memory index's state table with build rows of its
    own, its class's (`state_spec`) for any other."""
    return MEMORY_CHUNK_INDEX if (cls, scope) == ("memory", CHUNKS_SCOPE) else state_spec(cls)


# Provisional, until a measurement on a corpus of production size pins them.
# The rows one fill statement copies, about.
# not a setting: a fill statement must end inside FILL_TIME_LIMIT_SECONDS.
FILL_BATCH_ROWS: Final = 40_000
# The keys a reader of the candidates takes beyond its page: an index row that is not
# the servable head of its key uses one up.
CANDIDATE_SPARE_KEYS: Final = 10
# Dead rows (index rows that are not the servable head of their key) that start a build:
# more than this share of the index, that is more dead rows than live ones. Every new
# version of a key kills its last one, metadata copies included, so a namespace rebuilds
# after about as many indexed versions as it holds heads. There is no age bound: a dead
# row is the vector of a version `loom.memory_embeddings` still holds, and content
# leaves both tables by the erasure drop, the purge request and the retention TTL.
DEAD_ROWS_SHARE: Final = 0.5

# What an index row copies from the `loom.memory_embeddings` row it mirrors: the
# identity, the scope, the model, the key, the version and `created_at`, which the
# retention TTL of both tables reads, and a vector, the row's value vector or its key
# vector. Its retention stamps are set by `ch.insert` on a write, as the source row's
# are, and copied from the source row by the build's fill. `actor` and `source_class`
# stay in the source table, as `content_excerpt` and every other column a search
# returns.
COPIED_COLUMNS: Final = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "scope",
    "embedding_model",
    "memory_key",
    "version",
    "created_at",
    "embedding",
)
# The legs of an index row: the memory's value vector, and its key vector.
Leg = Literal["value", "key"]
LEGS: Final[tuple[Leg, ...]] = ("value", "key")
# The partition key of the index table: one graph per read set and model.
PARTITION_COLUMNS: Final = ("org", "namespace", "embedding_model", "scope")

# A row's key in a namespace's index: (scope, agent, user_id, session_id, memory_key,
# version, leg).
Key = tuple[str, str, str, str, str, int, str]


def parse_key(raw: Any) -> Key:
    """A key as a `build` row's `detail` holds it: a list of seven values. A key of six,
    as the release before kept a recall sample, raises ValueError, which starts a new
    sample."""
    scope, agent, user_id, session_id, memory_key, version, leg = raw
    if leg not in LEGS:
        raise ValueError(f"not a leg: {leg!r}")
    return (
        str(scope),
        str(agent),
        str(user_id),
        str(session_id),
        str(memory_key),
        int(version),
        str(leg),
    )


def leg_of(key: Key) -> str:
    """The leg a key's row is of, which the build's recall check scores apart."""
    return key[6]


def fact_candidates(limit: int, per_row: float, ceiling: int) -> int | None:
    """The candidates a graph read of a fact statement of `limit` rows asks for, at most
    `ceiling` (`vector_index_candidate_ceiling`). The statement orders as the scan does,
    by the value distance on either axis, where a key row ranks nothing: the read asks for
    twice `per_row` (`vector_hnsw_rescore_multiplier`) candidates a row, and four at
    least, since half of them may be key rows. None when the statement's rows pass half
    the ceiling: a read of the ceiling's candidates, half of them key rows, would name
    fewer keys than the statement holds, and the search would pay for the graph read and
    the keyed read before it scans."""
    if 2 * limit > ceiling:
        return None
    return min(2 * max(candidate_count(limit, per_row), 2 * limit), ceiling)


def worn(counts: Mapping[str, int], state: IndexState) -> bool:
    """Whether the index is to be built again from an empty partition: it holds a row
    twice (two fills inserted one row), or more dead rows than live ones. A memory's
    value row and key row are two rows: `keys` counts the 7-tuple."""
    return counts["n"] != counts["keys"] or counts["dead"] > DEAD_ROWS_SHARE * counts["n"]


def servable(row: Mapping[str, Any]) -> bool:
    """The row predicate's terms that are fixed per row version: no tombstone, a status
    an unfiltered search serves and a type it reads. A search that widens any of them
    cannot read the index. `expires_at` and `valid_to` depend on the clock, so they stay
    post-filters of the read."""
    return (
        row.get("tombstoned_at") is None
        and str(row.get("status") or "active") in served_statuses()
        and row.get("memory_type") not in excluded_from_unfiltered_search()
    )


def index_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    targets: Mapping[tuple[str, str], tuple[str, int]],
    key_leg: bool,
) -> list[dict[str, Any]]:
    """The index rows of an embedding batch: a value row for every row that meets the
    row predicate, of a build unit in `targets`, (namespace, scope), whose vector is of
    the model and the width that unit's build names, and with `key_leg` a key row beside
    it when its key vector has that width too. A stub (no vector yet) has width 0 and
    gets none; a row with no key vector has key width 0 and gets no key row."""
    out = []
    for r in rows:
        target = targets.get((str(r["namespace"]), str(r["scope"])))
        if target is None or not servable(r):
            continue
        model, width = target
        if r["embedding_model"] != model or not r["embedding_dim"] == width == len(r["embedding"]):
            continue
        copied = {column: r[column] for column in COPIED_COLUMNS}
        out.append({**copied, "leg": "value"})
        key_vector = r.get("memory_key_embedding") or ()
        if key_leg and r.get("memory_key_embedding_dim") == width == len(key_vector):
            out.append({**copied, "embedding": key_vector, "leg": "key"})
    return out


def partition(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """The index table partition an index row goes to."""
    return tuple(row[column] for column in PARTITION_COLUMNS)

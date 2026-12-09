"""A namespace's document vector index: its state slots and what a write copies into it.

`loom.chunk_vector_state` holds at most three rows per namespace, one per slot. Each
slot has one kind of writer, so no writer overwrites another's fact:

- `method`: the namespace's document vector search method, `brute_force` or `hnsw`.
- `reset`: a request to build the index again from an empty partition; its `detail`
  holds the reason.
- `build`: what the index build did: `building`, `ready`, `failed` or `off`. Its
  `detail` names the reset, the model and the width the build is of, holds the walk's
  cursor, the counts of its last checks and the sampled keys a cut recall check has
  still to search, and `fill_started_at`, when its last fill statement started, by
  ClickHouse's clock. The row is written again each time the
  build is verified, so its `written_at` says when the index was last known whole.

`written_at` is the row's version: the newest row of a slot wins. A reset takes the
later of the clock of the ClickHouse replica that runs its insert and one millisecond
after the slot's newest row, so the resets of a namespace order as they were written
whatever the replicas' clocks, where the statement's sequentially consistent read sees
every acknowledged insert (ClickHouse Cloud and a single server). Rows of two slots
written on two replicas order by those replicas' clocks.

Pure: no I/O.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, Final, NamedTuple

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

# What a `build` row says.
BUILDING: Final = "building"
READY: Final = "ready"
FAILED: Final = "failed"
OFF: Final = "off"
# Why a build failed, in its `detail`.
CACHE_TOO_SMALL: Final = "cache_too_small"
RECALL_CHECK_FAILED: Final = "recall_check_failed"
# Where a `building` build is, in its `detail`: waiting to drop the partitions, copying
# the namespace's chunks, copying what a write left out, waiting for the graphs.
PHASE_DROP: Final = "drop"
PHASE_FILL: Final = "fill"
PHASE_CATCH_UP: Final = "catch_up"
PHASE_SETTLE: Final = "settle"

# Why an index is built again.
RESET_ERASURE: Final = "erasure"
RESET_REEMBED: Final = "reembed"
# The method was set to `hnsw`, or set again on a failed build.
RESET_SET: Final = "set"
# An erasure's reset says whether its partition drop is still to come, so a saga that
# stopped between the drop and its second reset writes that reset when it resumes.
DROP_PENDING: Final = "pending"
DROP_DONE: Final = "done"

# How long a process serves the state it read. An index is whole only once this
# period and a write's time limit have passed since its method row changed.
# not a setting: the wait before an index is called whole is derived from it.
STATE_CACHE_SECONDS: Final = 30.0
# How long after its start a fill statement of the index build can still commit. A drop
# that must not be followed by what such a statement read waits this long from the fill
# start. The statement itself is stopped sooner than this, by a margin the store names.
# not a setting: the fill statement and every wait before a drop share it.
FILL_TIME_LIMIT_SECONDS: Final = 120
# The key of a `build` row's `detail` that holds the start of its last fill statement.
FILL_STARTED_AT: Final = "fill_started_at"
# The other times a `build` row's `detail` holds, each ClickHouse's clock when the row
# that set it was written: when the build began, when it dropped the partitions, when
# it was first ready and when its last audit ended.
STARTED_AT: Final = "started_at"
DROPPED_AT: Final = "dropped_at"
READY_AT: Final = "ready_at"
AUDITED_AT: Final = "audited_at"
BUILD_TIMES: Final = (STARTED_AT, DROPPED_AT, READY_AT, AUDITED_AT)

# Provisional, until a measurement on a corpus of production size pins them.
# The rows one fill statement copies, about.
# not a setting: a fill statement must end inside FILL_TIME_LIMIT_SECONDS.
FILL_BATCH_ROWS: Final = 40_000
# The rows a candidate read may fetch at full precision before a search scans instead.
# not a setting: the build and the search must agree on it.
RESCORING_BOUND_ROWS: Final = 40_000
# The recall@10 a build must reach on the namespace's own vectors, against the exact scan.
RECALL_FLOOR: Final = 0.97

# What a candidate read asks for at the default page, and the candidate list the graph
# keeps while it is searched.
CANDIDATE_COUNT: Final = 160
SEARCH_CANDIDATE_LIST: Final = 256
# The rows ClickHouse reads at full precision from a part with a graph: sixteen for
# each candidate, the granule a candidate's row is in.
# not a setting: the table's granule and the candidate count give it.
RESCORED_ROWS_PER_GRAPH: Final = 16 * CANDIDATE_COUNT
# How many stored vectors the recall check searches, and how many neighbours of each.
RECALL_SAMPLE_VECTORS: Final = 30
RECALL_NEIGHBOURS: Final = 10
# The keys a reader of the candidates takes beyond its page: an index row whose chunk
# is no longer live uses one up.
CANDIDATE_SPARE_KEYS: Final = 10
# A search trusts a `ready` row this long after it was written.
# not a setting: the build and the search must agree on it.
STAMP_FRESH_SECONDS: Final = 600
# How often a ready index is compared with the namespace's live chunks.
# not a setting: it is the longest a live chunk stays out of an index.
AUDIT_SECONDS: Final = 3600
# Dead rows (index rows whose chunk is no longer live) that start a build: this share
# of the partition, or any at all once the build is this old.
DEAD_ROWS_SHARE: Final = 0.2
# not a setting: it is how long a retired chunk's vector stays in the index table.
DEAD_ROWS_SECONDS: Final = 7 * 86400
# The share of ClickHouse's vector index cache the graphs of the ready indexes may fill.
INDEX_CACHE_SHARE: Final = 0.8
# The time limit of the candidate read that verifies a ready index. It is longer than a
# search's: the read loads the graph on the replica it reaches.
# not a setting: the build's reads of the graph share it.
VERIFY_READ_SECONDS: Final = 60

# What a search reads through an index. Its candidate read asks for this many rows for
# each row of the page, and at least the floor.
CANDIDATES_PER_ROW: Final = 8
CANDIDATE_FLOOR: Final = 60
# The largest page whose candidate read asks for no more than the candidates a build
# records its rescoring estimate for. The vector leg of a default search asks for fewer
# rows, so the status of an index decides for this page what a default search decides.
# not a setting: the build's candidate count gives it.
DEFAULT_SEARCH_ROWS: Final = CANDIDATE_COUNT // CANDIDATES_PER_ROW
# Above this many candidates ClickHouse scans the partition and does not say so.
CANDIDATE_CEILING: Final = 1000
# The time limit of a search's candidate read.
# not a setting: a search that passes it is answered by the scan.
SEARCH_READ_SECONDS: Final = 1
# How long after a state row stops vouching for an index a search may still read it:
# the search's state can be one cache period old, and its candidate read runs its time
# limit. A drop of partitions a search may trust waits this long after that row.
# not a setting: the two bounds it is derived from give it.
SEARCH_HOLD_SECONDS: Final = STATE_CACHE_SECONDS + SEARCH_READ_SECONDS
# How long a process ranks a namespace by brute force after a read of its index failed.
# not a setting: it bounds the searches a broken index slows.
INDEX_SKIP_SECONDS: Final = 30.0

# Why a search ranked a namespace whose method is `hnsw` by brute force. The build is
# not ready, or is of another reset, model or width.
SKIP_BUILDING: Final = "building"
# The indexes' parts hold too many rows to rescore for the request's candidates.
SKIP_MERGING: Final = "merging"
# The request narrows the chunks, asks for more rows than a candidate read returns, or
# asks for brute force.
SKIP_FILTERED: Final = "filtered"
SKIP_PAGE_SIZE: Final = "page_size"
SKIP_REQUESTED: Final = "requested"
# No `ready` row vouches for the index: its stamp is stale or older than the beat of a
# process below the migration, or the state or the fleet could not be read.
SKIP_UNVERIFIED: Final = "unverified"
# A read of the index failed, passed its time limit or returned a short page.
SKIP_FAILED: Final = "failed"
SKIP_REASONS: Final = (
    SKIP_BUILDING,
    SKIP_MERGING,
    SKIP_FILTERED,
    SKIP_PAGE_SIZE,
    SKIP_REQUESTED,
    SKIP_UNVERIFIED,
    SKIP_FAILED,
)
# The reasons an answer names in `degraded`: the others are how the method works.
NOTED_SKIPS: Final = frozenset({SKIP_UNVERIFIED, SKIP_FAILED})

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


class IndexState(NamedTuple):
    """What the state table holds for one namespace, as the index build reads it: the
    newest row of each slot, with every age computed by ClickHouse from its own clock.
    A slot with no row reads as its empty value."""

    org: str
    namespace: str
    method: str
    method_age_ms: int
    # The version of the newest reset, in milliseconds; 0 with none.
    reset: int
    # That reset is an erasure's whose partition drop is still to come.
    reset_pending: bool
    build: str
    build_age_ms: int
    detail: dict[str, Any]
    # Milliseconds since each of BUILD_TIMES the build row holds.
    ages_ms: dict[str, int]
    # When the build row was written, by ClickHouse's clock; None with no build row.
    build_written_at: datetime | None = None

    def names(self, *, model: str, width: int) -> bool:
        """Whether the build row is of the newest reset, this model and this width."""
        d = self.detail
        return (d.get("reset"), d.get("model"), d.get("width")) == (self.reset, model, width)

    def fresh(self, *, later_ms: int = 0) -> bool:
        """Whether the build row is one a search still trusts, `later_ms` after the
        state was read: it was written in the last ten minutes."""
        return self.build_age_ms + later_ms <= STAMP_FRESH_SECONDS * 1000

    def refusal(self, *, model: str, width: int, below_age_ms: int, later_ms: int = 0) -> str:
        """Why a search of `model` at `width` may not read the index, `later_ms` after
        the state was read; '' when it may. `below_age_ms` is the age, at that read, of
        the newest beat of a process below the migration. A search reads an index whose
        method is `hnsw` and whose `ready` row names the newest reset, the model and
        the width, with no erasure's drop to come, and was written in the last ten
        minutes and after that beat."""
        if (
            self.method != HNSW
            or self.build != READY
            or self.reset_pending
            or not self.names(model=model, width=width)
        ):
            return SKIP_BUILDING
        if not self.fresh(later_ms=later_ms) or self.build_age_ms >= below_age_ms:
            return SKIP_UNVERIFIED
        return ""

    def rescored_rows(self) -> int:
        """The rows a candidate read of `CANDIDATE_COUNT` candidates fetches at full
        precision, as the build last recorded them; the bound itself where the row
        holds no count, so a search of it scans."""
        estimate = self.detail.get("estimate")
        if isinstance(estimate, int) and not isinstance(estimate, bool) and estimate >= 0:
            return estimate
        return RESCORING_BOUND_ROWS

    def counted_rows(self) -> int:
        """The index rows the build counted when it last wrote the row; 0 where the
        row holds no count. The index table loses rows only by a partition drop, so an
        index that returns fewer is not the one the row vouches for."""
        rows = self.detail.get("rows")
        return rows if isinstance(rows, int) and not isinstance(rows, bool) and rows > 0 else 0


def index_state(row: Mapping[str, Any]) -> IndexState:
    """One row of the build's state read as an `IndexState`. A `detail` that is not a
    JSON object reads as empty, so its build names no reset and is built again."""
    try:
        detail = json.loads(row.get("build_detail") or "{}")
    except ValueError:
        detail = {}
    return IndexState(
        org=str(row["org"]),
        namespace=str(row["namespace"]),
        method=str(row.get("method") or ""),
        method_age_ms=int(row.get("method_age_ms") or 0),
        reset=int(row.get("reset") or 0),
        reset_pending=bool(row.get("reset_pending")),
        build=str(row.get("build") or ""),
        build_age_ms=int(row.get("build_age_ms") or 0),
        detail=detail if isinstance(detail, dict) else {},
        ages_ms={
            key: int(row[f"{key}_age_ms"])
            for key in BUILD_TIMES
            if row.get(f"{key}_age_ms") is not None
        },
        build_written_at=row.get("build_written_at") if row.get("build") else None,
    )


# A chunk's key in a namespace's index: its address, its position and its ingestion.
Key = tuple[str, int, int]


def kept_sample(held: object) -> tuple[list[Key], int, int]:
    """What a recall check that a pass cut kept in the `build` row's `detail`: the
    sampled keys it has still to search, and how many exact neighbours the ones it
    searched found and had. No key and no count when the row holds none, or a value
    that is not one: the check then starts with a new sample."""
    if not isinstance(held, dict):
        return [], 0, 0
    try:
        left = [(str(uri), int(idx), int(version)) for uri, idx, version in held["left"]]
        return left, int(held["hits"]), int(held["wanted"])
    except (KeyError, TypeError, ValueError):
        return [], 0, 0


def neighbours_found(found: Mapping[Any, float], exact: Mapping[Any, float]) -> tuple[int, int]:
    """How many of one vector's exact neighbours the index returned, and how many
    exact neighbours it has: `found` and `exact` map chunk keys to their distance from
    the vector. An exact neighbour nearer than the farthest of them is found by its
    key. The chunks at that farthest distance tie for the places left (one text under
    many addresses), and of more of them than a read has candidates the graph returns
    some and the exact scan names others: any other found key that is no farther than
    that distance takes one of those places."""
    if not exact:
        return 0, 0
    edge = max(exact.values())
    nearer = {key for key, distance in exact.items() if distance < edge}
    tied = sum(
        key in exact or distance <= edge for key, distance in found.items() if key not in nearer
    )
    return len(nearer & found.keys()) + min(len(exact) - len(nearer), tied), len(exact)


def candidate_count(limit: int) -> int:
    """The candidates a search of `limit` rows asks the index for."""
    return max(CANDIDATE_FLOOR, CANDIDATES_PER_ROW * limit)


def rescored_by(estimate: int, candidates: int) -> float:
    """The rows a read of `candidates` candidates fetches at full precision, at most,
    from indexes whose builds recorded `estimate` for `CANDIDATE_COUNT` candidates.
    ClickHouse rescores a granule for each candidate, so the figure grows with the
    count: exact for a part whose graph caps it, high for a part with no graph or with
    fewer rows, which the estimate already counts in full."""
    return estimate * max(1.0, candidates / CANDIDATE_COUNT)


def drop_to_come(rows: Iterable[Mapping[str, Any]], namespace: str) -> bool:
    """Whether the index build has still to drop the partitions of a namespace whose
    method was turned off, from an org's state rows: a `method` row that is not `hnsw`
    and no `build` row that says `off`. A search may read such an index for
    `SEARCH_HOLD_SECONDS` after the method row, and the build drops it later than
    that."""
    held = {r.get("slot"): r.get("value") for r in rows if r.get("namespace") == namespace}
    return held.get(METHOD) not in (None, HNSW) and held.get(BUILD) != OFF


# A chunk's key across namespaces, as a search's keyed read takes it.
ChunkKey = tuple[str, str, int, int]


def nearest_unretired(
    candidates: Iterable[Mapping[str, Any]], keep: int
) -> tuple[dict[ChunkKey, float], bool]:
    """Of a candidate read's rows, nearest first: the first `keep` keys whose version
    is not flagged retired, each once with its distance, and whether more such keys
    followed them."""
    nearest: dict[ChunkKey, float] = {}
    more = False
    for row in candidates:
        if row["retired"]:
            continue
        key = (
            str(row["namespace"]),
            str(row["source_uri"]),
            int(row["chunk_idx"]),
            int(row["doc_version"]),
        )
        if key in nearest:
            continue
        if len(nearest) == keep:
            more = True
            break
        nearest[key] = float(row["distance"])
    return nearest, more


def recall(hits: int, wanted: int) -> float:
    """The share of the exact neighbours the index returned, over every sampled vector.
    1.0 when the exact scans returned nothing: an index of no chunk, or of one, has
    nothing to miss."""
    return hits / wanted if wanted else 1.0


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

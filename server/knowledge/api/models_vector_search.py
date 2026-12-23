"""Wire models of a namespace's document vector search method: the choice between
brute force and an HNSW index, and the status of the index.

`brute_force` (the default; a namespace that never set the method reads as it): brute
force (full scan). Compares the query with every chunk of the namespace. Highest
recall; time grows with the namespace.

`hnsw`: HNSW index. Takes candidates from a graph index, then ranks them exactly.
Approximate; faster on a large namespace; stores the vectors a second time and uses
ClickHouse memory. Filtered searches still use brute force.

The set is closed: any other word is refused as an invalid value.

The status also reports each vector class's default method, a platform setting. No
search reads it: a namespace with no `method` row is searched by brute force. The memory
default sets the method of a write's conflict check candidate read in such a namespace.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from server.core.vectors.index import classes
from server.knowledge.domain.vector_copy import CopyState
from server.knowledge.domain.vector_search_option import Method, Reason, State
from server.operations.reply_shape import ReplyResume


class VectorSearchStatusInput(ReplyResume):
    """Read a namespace's document vector search method and the status of its index."""

    org: str
    namespace: str


class VectorSearchSetInput(BaseModel):
    """Set a namespace's document vector search method. Setting the method the
    namespace holds changes nothing, except `hnsw` on a failed build, which starts the
    build again."""

    org: str
    namespace: str
    # 'brute_force' is never refused. 'hnsw' is refused, with the sentence in the
    # error, while the status answers `eligible: false`.
    method: Method
    # True changes nothing and answers the status, with the estimate, the reference
    # figures and the refusal a real call would get.
    dry_run: bool = False


class VectorSearchEstimate(BaseModel):
    """What an HNSW index of the namespace's live chunks takes."""

    # Bytes the index table adds on disk: the vectors a second time, and the graph.
    storage_bytes: int
    # Bytes the graph takes in ClickHouse's vector index cache once loaded: the
    # allocator's block model of one graph of the namespace's live chunks.
    memory_bytes: int
    # Seconds the build takes, at least.
    build_seconds: int


class VectorSearchReference(BaseModel):
    """The published benchmark row nearest the namespace's size, at the deployment's
    vector width, for the default search, on synthetic vectors."""

    chunks: int
    dims: int
    # recall@10 against the exact top ten.
    recall_hnsw: float
    recall_brute_force: float
    p95_hnsw_ms: float
    p95_brute_force_ms: float


class VectorClassDefault(BaseModel):
    """One vector class and its default method, a platform setting no search reads."""

    # The class: documents, memory, code, conversations, entities, tracker or other.
    vector_class: classes.VectorClass
    # The class's default method. No search reads it: a namespace with no `method` row is
    # searched by brute force. The memory default sets the method of a write's conflict
    # check candidate read in such a namespace.
    method: classes.Method
    # The class's tables read exactly although the method is codes_first: their vector
    # column carries no Quantized codec.
    exact_tables: list[str] = Field(default_factory=list, max_length=32)


class VectorIvfStatus(BaseModel):
    """The clusters of a namespace whose method is `ivf`, read through its coded copy."""

    # The serving centroid generation; 0 while the copy is read as one cluster.
    generation: int = 0
    # The serving generation's clusters; null at generation 0.
    clusters: int | None = None
    # Why there are fewer clusters than rows / vector_ivf_target_cluster_rows: 'router'
    # (the router's cap of 32,768), 'sample_memory' (the training sample's memory) or ''.
    clusters_capped_by: str = ""
    # Clusters a search probes besides the fresh tier, and the codes it rescores as a
    # multiple of its candidates: the larger of the setting and the build's recall check.
    probes: int = 0
    codes_multiplier: int = 0
    # Rows of no cluster, which every search reads (the fresh tier): from the hourly
    # count, or from when the generation was served when that is newer.
    fresh_rows: int = 0
    # Whether upkeep of the clusters is under way or due: a split not finished, a cluster
    # past twice vector_ivf_target_cluster_rows at the last count, a cluster a purge took
    # rows from not re-centred yet, or a generation older than the serving one not
    # deleted yet.
    recentre_due: bool = False
    # recall@10 of the clusters against the exact scan of the copy, counting ties and
    # strictly by key, from the check of the serving generation or of a build under way
    # or failed; null before one, and while a ready build serves no generation.
    checked_recall: float | None = None
    checked_recall_strict: float | None = None
    # clustering, verifying, ready, failed, queued, or '' before the build begins.
    phase: str = ""
    # One sentence on why the copy is read as one cluster, why the build failed or what
    # it waits for; '' otherwise.
    detail: str = ""


class VectorCopyStatus(BaseModel):
    """The namespace's coded copy of its vectors, which searches rescore from once ready."""

    # 'waiting' (the upgrade that writes copies is not on every replica yet), 'queued'
    # (a build slot is to come), 'backfilling' or 'ready'.
    state: CopyState
    # Rows copied and rows to copy, of the serving model. `copied` is an upper bound (a
    # batch counts every row of the addresses it walked), never shown past `total`.
    copied: int = 0
    total: int = 0
    # Whole percent of copied over total, rounded down; 100 only once ready. The CLI and
    # the dashboard print this figure.
    progress: int = Field(default=0, ge=0, le=100)
    started_at: datetime | None = None
    ready_at: datetime | None = None
    # Why a copy that was ready is filled again: 'copy_rows_missing', or ''.
    reason: str = ""


class VectorSearchStatusOutput(BaseModel):
    # What knowledge.vector_search_set chose; 'brute_force' for a namespace that never
    # set it, and for one whose method row says 'ivf', which that op does not write: its
    # `ivf` block holds that method's state.
    method: Method
    # 'off': no index. 'ready': the index a search reads is built. 'failed': the build
    # failed. 'building': the index is not built yet, or is of another model or width.
    state: State
    # Whether a search of the namespace that sets only its query uses the index now.
    serving: bool
    # Why that search does not use the index, for a namespace whose method is 'hnsw':
    # '' when it serves, else building, merging, page_size, filtered, unverified,
    # erasure, fleet_upgrading, recall_check_failed, queued (the build waits for a free
    # build slot), held (its graphs would pass the vector index memory budget, or fit
    # and its recall check waits for a build slot) or disabled.
    reason: Reason = ""
    # One sentence on what `reason` means and what ends it; '' when the index serves.
    detail: str = ""
    # The embedding model the build is of, or would be.
    embedding_model: str
    # The vector width, in dimensions, the build is of, or would be.
    embedding_dim: int
    # The namespace's live chunks of that model.
    chunks_live: int
    # The rows the index holds.
    chunks_indexed: int = 0
    # The share, 0 to 1, of the index's rows whose chunk is no longer live.
    dead_share: float = 0.0
    # The parts the index is stored in.
    parts: int = 0
    # recall@10 of the index against the exact scan on 30 of the namespace's own
    # chunks, from the last build; null before a build checked it.
    checked_recall: float | None = None
    # When the build was first ready; null before that.
    built_at: datetime | None = None
    # When the index build last verified the index; null unless the state is 'ready'.
    verified_at: datetime | None = None
    # The index's bytes on disk.
    index_bytes: int = 0
    # The bytes the index's graphs take in ClickHouse's vector index cache once loaded,
    # as the build last counted them, or the block model of their parts where it has not.
    memory_bytes: int = 0
    # How memory_bytes was counted: 'observed' (the cache's growth when the build loaded
    # the graphs) or 'block_capacity' (the allocator's block model of their parts).
    memory_counted_by: Literal["observed", "block_capacity"] = "block_capacity"
    # The setting that holds or queues the build: vector_index_memory_budget_bytes,
    # vector_index_memory_org_share_max, vector_index_builds_in_flight or
    # vector_index_builds_in_flight_per_org; '' when none does.
    budget_limit: str = ""
    # What an index of the namespace's live chunks would take.
    estimate: VectorSearchEstimate
    # Null until the benchmark has a row at the deployment's vector width.
    reference: VectorSearchReference | None = None
    # Whether 'hnsw' may be set now.
    eligible: bool
    # The sentence a set to 'hnsw' is refused with; '' when eligible.
    refusal: str = ""
    # Every vector class with its default method, in the order documents, memory, code,
    # conversations, entities, tracker, other. Deployment-wide: no namespace's data.
    class_defaults: list[VectorClassDefault] = Field(default_factory=list, max_length=7)
    # For a namespace whose method row says `ivf`: its clusters; null otherwise.
    ivf: VectorIvfStatus | None = None
    # The namespace's coded copy; null for a namespace with no live chunk and no copy.
    vector_copy: VectorCopyStatus | None = None


class VectorSearchSetOutput(VectorSearchStatusOutput):
    # Whether the call wrote a state row; always false on a dry run.
    changed: bool = False

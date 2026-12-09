"""Wire models of a namespace's document vector search method: the choice between
brute force and an HNSW index, and the status of the index.

`brute_force` (the default; a namespace that never set the method reads as it): brute
force (full scan). Compares the query with every chunk of the namespace. Highest
recall; time grows with the namespace.

`hnsw`: HNSW index. Takes candidates from a graph index, then ranks them exactly.
Approximate; faster on a large namespace; stores the vectors a second time and uses
ClickHouse memory. Filtered searches still use brute force.

The set is closed: any other word is refused as an invalid value.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from server.knowledge.domain.vector_search_option import Method, Reason, State


class VectorSearchStatusInput(BaseModel):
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
    # Bytes of the graph ClickHouse loads into its vector index cache.
    memory_bytes: int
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


class VectorSearchStatusOutput(BaseModel):
    # What was chosen; 'brute_force' for a namespace that never set it.
    method: Method
    # 'off': no index. 'building', 'ready', 'failed': what the index build last wrote.
    state: State
    # Whether an unfiltered search of the namespace uses the index now.
    serving: bool
    # Why not, for a namespace whose method is 'hnsw': '' when it serves, else one of
    # building, merging, unverified, erasure, fleet_upgrading, recall_check_failed,
    # cache_too_small, disabled; and one sentence.
    reason: Reason = ""
    detail: str = ""
    # The model and the vector width the build is of, or would be.
    embedding_model: str
    embedding_dim: int
    # The namespace's live chunks, the rows the index holds, the share of those rows
    # whose chunk is no longer live, and the index's parts.
    chunks_live: int
    chunks_indexed: int = 0
    dead_share: float = 0.0
    parts: int = 0
    # recall@10 of the index against the exact scan on 30 of the namespace's own
    # chunks, from the last build; null before a build checked it.
    checked_recall: float | None = None
    # When the build was first ready, and when the index worker last verified it.
    built_at: datetime | None = None
    verified_at: datetime | None = None
    # The index's bytes on disk and the bytes of its graphs ClickHouse loads.
    index_bytes: int = 0
    memory_bytes: int = 0
    estimate: VectorSearchEstimate
    # Null until the benchmark has a row at the deployment's vector width.
    reference: VectorSearchReference | None = None
    # Whether 'hnsw' may be set now, and the sentence when it may not.
    eligible: bool
    refusal: str = ""


class VectorSearchSetOutput(VectorSearchStatusOutput):
    # Whether the call wrote a state row; always false on a dry run.
    changed: bool = False
